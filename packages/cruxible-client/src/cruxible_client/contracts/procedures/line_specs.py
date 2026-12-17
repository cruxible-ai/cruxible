"""Governed LineSpec artifact: one stable instantiation of an accepted Procedure."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    field_validator,
    model_validator,
)

from cruxible_client.contracts.artifacts import (
    ArtifactIdentity,
    ArtifactLifecycle,
    ArtifactPin,
)
from cruxible_client.contracts.canonical import (
    ArtifactDigest,
    normalize_canonical,
    pretty_canonical_bytes,
    typed_digest,
)
from cruxible_client.contracts.capabilities import (
    Capability,
    CapabilityLookup,
    CapabilityRef,
    is_reserved_capability_name,
)
from cruxible_client.contracts.capability_fit import (
    BINDING_UNDECLARED,
    BINDING_UNFIT,
    BindingFit,
    EffectUnequal,
    FitKind,
    Fits,
    FitSide,
    FitUnresolved,
    TruncationUnfit,
    Unfit,
    binding_undeclared_message,
    binding_undeclared_repair,
    binding_unfit_message,
    binding_unfit_repair,
    record_fits,
)
from cruxible_client.contracts.captures import (
    CaptureContract,
    CaptureContractAny,
    CaptureContractV1,
    NamedCaptureContract,
)
from cruxible_client.contracts.claim_evidence import FindingKind
from cruxible_client.contracts.diagnostics import CompilerDiagnostic
from cruxible_client.contracts.errors import (
    FormatError,
    path_addressable_refusal,
    path_addressable_value_error,
)
from cruxible_client.contracts.governance import PermissionTier
from cruxible_client.contracts.procedures.acquisition_rules import (
    LineAcquisitionRule,
    validate_acquisition_keys,
)
from cruxible_client.contracts.procedures.artifacts import AcceptedProcedure
from cruxible_client.contracts.procedures.extract import DeclaredCaptureKind
from cruxible_client.contracts.procedures.models import (
    AUTHORITY_RUNG,
    RUNG_AUTHORITY,
    AuthorityVerb,
    ProcedureBudget,
    ProcedureDefinition,
    ProcedureHardCaps,
)
from cruxible_client.contracts.procedures.slots import ProcedureSlot
from cruxible_client.contracts.procedures.trigger_rules import (
    validate_trigger_input,
)
from cruxible_client.contracts.procedures.windows import (
    CaptureEventNameSelector,
)
from cruxible_client.contracts.provider_operations import (
    ContractLookup,
    LineBinding,
    capture_fields,
    capture_list_fields,
)
from cruxible_client.contracts.provider_registration import DeclaredOperation, ProviderDeclares
from cruxible_client.contracts.providers import (
    AcceptedProvider,
    RuntimeProvider,
    is_runtime_provider,
)
from cruxible_client.contracts.semantic import SemanticAddress
from cruxible_client.contracts.shapes import Contract, ContractRef, EnumResolver

_LINE_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,255}$")


class LineSpecFormatError(FormatError):
    """A LineSpec artifact, closure, or successor transition is invalid."""


class _StrictLineModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _pin_key(pin: ArtifactPin) -> tuple[bytes, bytes, bytes]:
    return (
        pin.role.encode("utf-8"),
        pin.target.qualified.encode("utf-8"),
        pin.artifact_digest.encode("ascii"),
    )


def _decimal_wrapper(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or tuple(value) != ("$decimal",):
        raise ValueError("LineSpec epsilon must be a canonical $decimal wrapper")
    spelling = value["$decimal"]
    if not isinstance(spelling, str):
        raise ValueError("LineSpec epsilon decimal must be text")
    try:
        decimal = Decimal(spelling)
    except InvalidOperation as exc:
        raise ValueError("LineSpec epsilon is not a decimal") from exc
    if not decimal.is_finite() or decimal < 0 or decimal > 1:
        raise ValueError("LineSpec epsilon must be in [0,1]")
    canonical = format(decimal, "f")
    if "." in canonical:
        canonical = canonical.rstrip("0").rstrip(".")
    if canonical in {"", "-0"}:
        canonical = "0"
    if spelling != canonical:
        raise ValueError("LineSpec epsilon decimal spelling is not canonical")
    return {"$decimal": spelling}


def _canonical_object(value: object) -> object:
    normalized = normalize_canonical(value)
    if not isinstance(normalized, dict):
        raise ValueError("LineSpec parameters must be a canonical object")
    return normalized


LineAuthority = AuthorityVerb

_Count = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
_Positive = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]


class LineBudgets(_StrictLineModel):
    """A Line's operating budget: each limit within its Procedure's hard cap.

    Wall clock, provider calls and capture bytes are always stated (authoring
    fills an unstated one with the cap). Items, result bytes and read rows are
    optional: a Line that states none runs under the cap.
    """

    max_wall_clock_microseconds: _Positive
    max_provider_calls: _Count
    max_capture_bytes: _Count
    max_items: _Positive | None = Field(default=None, exclude_if=lambda value: value is None)
    max_result_bytes: _Positive | None = Field(default=None, exclude_if=lambda value: value is None)
    max_read_rows: _Positive | None = Field(default=None, exclude_if=lambda value: value is None)

    def widened(self, caps: ProcedureHardCaps) -> tuple[str, ...]:
        """Each limit that exceeds its cap, as ``name value > cap``."""

        limits: dict[str, int | None] = {
            "max_wall_clock_microseconds": caps.max_wall_clock.microseconds,
            "max_provider_calls": caps.max_provider_calls,
            "max_capture_bytes": caps.max_capture_bytes,
            "max_items": caps.max_items,
            "max_result_bytes": caps.max_result_bytes,
            "max_read_rows": caps.max_read_rows,
        }
        found = []
        for name, cap in limits.items():
            value = getattr(self, name)
            if value is not None and cap is not None and value > cap:
                found.append(f"{name} {value} > {cap}")
        return tuple(found)

    def budget(self, caps: ProcedureHardCaps) -> ProcedureBudget:
        """The run budget this Line states; an unstated optional limit is the cap's."""

        from cruxible_client.contracts.captures import CanonicalDuration
        from cruxible_client.contracts.procedures.reads import effective_read_rows

        return ProcedureBudget(
            wall_clock=CanonicalDuration(microseconds=self.max_wall_clock_microseconds),
            max_provider_calls=self.max_provider_calls,
            max_capture_bytes=self.max_capture_bytes,
            max_items=self.max_items,
            max_result_bytes=self.max_result_bytes
            if self.max_result_bytes is not None
            else caps.max_result_bytes,
            max_read_rows=effective_read_rows(self.max_read_rows, caps.max_read_rows),
        )


class LineBudgetsInput(_StrictLineModel):
    """The budget a Line author states; each unstated required limit defaults to the cap."""

    max_wall_clock_microseconds: _Positive | None = None
    max_provider_calls: _Count | None = None
    max_capture_bytes: _Count | None = None
    max_items: _Positive | None = None
    max_result_bytes: _Positive | None = None
    max_read_rows: _Positive | None = None

    def filled(self, caps: ProcedureHardCaps) -> LineBudgets:
        def stated(value: int | None, cap: int) -> int:
            return cap if value is None else value

        return LineBudgets(
            max_wall_clock_microseconds=stated(
                self.max_wall_clock_microseconds, caps.max_wall_clock.microseconds
            ),
            max_provider_calls=stated(self.max_provider_calls, caps.max_provider_calls),
            max_capture_bytes=stated(self.max_capture_bytes, caps.max_capture_bytes),
            max_items=self.max_items,
            max_result_bytes=self.max_result_bytes,
            max_read_rows=self.max_read_rows,
        )


def caps_line_budgets(caps: ProcedureHardCaps) -> LineBudgets:
    """The budget of a Line that states none: the hard caps themselves."""

    return LineBudgets(
        max_wall_clock_microseconds=caps.max_wall_clock.microseconds,
        max_provider_calls=caps.max_provider_calls,
        max_capture_bytes=caps.max_capture_bytes,
        max_items=caps.max_items,
    )


_BINDING_KEY_RE = re.compile(r"^(?:[a-z][a-z0-9_.-]{0,127}\.)*[a-z][a-z0-9_]{0,63}$")


def _binding_keys(value: dict[str, LineBinding]) -> dict[str, LineBinding]:
    for key in value:
        if not _BINDING_KEY_RE.fullmatch(key):
            raise ValueError(
                f"Line binding key {key!r} is a slot, or <invoke node path>.<slot> for a child"
            )
    return dict(sorted(value.items(), key=lambda item: item[0].encode("utf-8")))


class LineFindings(_StrictLineModel):
    inbox: tuple[FindingKind, ...] = ()

    @field_validator("inbox", mode="before")
    @classmethod
    def _retired_kind(cls, value: object) -> object:
        if isinstance(value, (list, tuple)) and "held_by_precedence" in value:
            raise ValueError(
                "cruxible.line.finding_kind_retired: held_by_precedence is retired; "
                "use held_disagrees for conflicting values (equal values are quiet no-ops)"
            )
        return value

    @field_validator("inbox")
    @classmethod
    def _unique(cls, value: tuple[FindingKind, ...]) -> tuple[FindingKind, ...]:
        if len(set(value)) != len(value):
            raise ValueError("findings.inbox kinds must be distinct")
        return value


class LineSpec(_StrictLineModel):
    """One instantiation of an exact Procedure version, with every slot bound.

    ``procedure`` pins the exact Procedure version the Line runs. ``bindings``
    holds one exact ``{build, operation}`` per slot, including the slots of
    invoked children (keyed ``<invoke node path>.<slot>``); core records them
    when the Line is accepted, and runs never rebind. ``acquisition`` declares
    the run's acquisition rule per capture output (``<alias>.<field>``); a
    capture output it names no rule for runs under the core default
    (``CORE_DEFAULT_ACQUISITION_RULE``).

    When it runs is not the Line's to say: every Trigger aimed at it is its own
    governed artifact, and Triggers drive it only while the Line is enabled.
    ``trigger_input`` binds the triggering Capture to one named Source input,
    and ``trigger_event`` declares the exact Capture event that input accepts.
    ``occurrence_epoch`` advances exactly when that acceptance changes.
    ``budgets`` is the Line's operating budget; it must fit within the
    Procedure's hard caps (the Procedure declares no budget of its own).

    A Mandate pins the Line's exact digest, so changing the Procedure version,
    the parameters or any binding is a new Line digest and renews the grant.
    """

    artifact_format: Literal["cruxible-line-v8", "cruxible-line-v9"] = "cruxible-line-v8"
    identity: ArtifactIdentity
    occurrence_epoch: int = Field(ge=1, le=2**63 - 1)
    procedure: ArtifactPin
    parameters: object
    bindings: dict[str, LineBinding] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    acquisition: dict[str, LineAcquisitionRule] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    findings: LineFindings = Field(
        default_factory=LineFindings, exclude_if=lambda value: not value.inbox
    )
    max_authority: LineAuthority
    trigger_input: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_.-]{0,127}$")
    trigger_event: CaptureEventNameSelector | None = None
    budgets: LineBudgets
    epsilon: object
    lifecycle: ArtifactLifecycle = ArtifactLifecycle()

    _canonical_objects = field_validator("parameters", mode="before")(_canonical_object)
    _epsilon = field_validator("epsilon", mode="before")(_decimal_wrapper)
    _bindings = field_validator("bindings")(_binding_keys)
    _acquisition = field_validator("acquisition")(validate_acquisition_keys)

    @model_validator(mode="before")
    @classmethod
    def _default_secret_format(cls, data: object) -> object:
        if isinstance(data, Mapping) and "artifact_format" not in data:
            bindings = data.get("bindings")
            if isinstance(bindings, Mapping) and any(
                (isinstance(b, Mapping) and bool(b.get("secrets")))
                or bool(getattr(b, "secrets", None))
                for b in bindings.values()
            ):
                return {**data, "artifact_format": "cruxible-line-v9"}
        return data

    @model_validator(mode="after")
    def _shape(self) -> "LineSpec":
        if self.identity.kind != "Line" or not _LINE_NAME_RE.fullmatch(self.identity.name):
            raise path_addressable_value_error(
                code="cruxible.line.identity_invalid",
                kind="Line",
                value=self.identity.qualified,
                pattern=_LINE_NAME_RE.pattern,
                detail="must be kind Line" if self.identity.kind != "Line" else None,
            )
        if self.procedure.role != "procedure" or self.procedure.target.kind != "Procedure":
            raise ValueError("a Line pins one exact Procedure version with role procedure")
        if (self.trigger_input is None) != (self.trigger_event is None):
            raise ValueError("a trigger input and its accepted trigger_event come together")
        has_secrets = any(binding.secrets for binding in self.bindings.values())
        if (self.artifact_format == "cruxible-line-v9") != has_secrets:
            raise ValueError(
                "a Line binding provider secret slots is cruxible-line-v9; "
                "one without secret bindings stays cruxible-line-v8"
            )
        return self

    @property
    def pins(self) -> tuple[ArtifactPin, ...]:
        """The exact versions this Line runs: its Procedure and every bound build."""

        found = {self.procedure, *(binding.build for binding in self.bindings.values())}
        return tuple(sorted(found, key=_pin_key))


class EphemeralLineSpec(_StrictLineModel):
    """What a direct run instantiates, recorded with the run by digest.

    A direct ``procedure run`` has no accepted Line: its exact Procedure
    version, parameters, every slot's binding (named or fitted when the request
    is admitted) and its acquisition overrides form this spec. A direct run never
    egresses (its lane runs no outward terminal), so it can act at most as
    propose would allow and in practice observes.
    """

    tag: Literal["cruxible-ephemeral-line-spec-v3"] = "cruxible-ephemeral-line-spec-v3"
    procedure: ArtifactPin
    parameters: object
    bindings: dict[str, LineBinding] = Field(default_factory=dict)
    acquisition: dict[str, LineAcquisitionRule] = Field(default_factory=dict)
    #: The run's operating budget: a direct run states none, so it runs under
    #: its Procedure's hard caps (``caps_budget``), recorded here by digest.
    budget: ProcedureBudget

    _canonical_parameters = field_validator("parameters", mode="before")(normalize_canonical)
    _bindings = field_validator("bindings")(_binding_keys)
    _acquisition = field_validator("acquisition")(validate_acquisition_keys)


def ephemeral_line_spec_digest(spec: EphemeralLineSpec) -> str:
    return typed_digest(
        ArtifactDigest,
        "cruxible-ephemeral-line-spec-v3",
        spec.model_dump(mode="json", exclude={"tag"}),
    ).tagged


def line_slots(
    definition: ProcedureDefinition,
    *,
    child: Mapping[str, ProcedureDefinition] | None = None,
    prefix: str = "",
    depth: int = 0,
) -> dict[str, ProcedureSlot]:
    """Every slot a Line must bind: this Procedure's, then each invoked child's.

    ``child`` maps an invoke node path (``a``, ``a.b``) to the definition it
    invokes. A child's slots are keyed ``<invoke node path>.<slot>``.
    """

    from cruxible_client.contracts.procedures.nodes import InvokeNode

    if depth > 16:
        raise ValueError("invoked Procedures nest too deeply to bind")
    found: dict[str, ProcedureSlot] = {
        prefix + name: slot for name, slot in definition.slots.items()
    }
    for node in definition.nodes:
        if isinstance(node, InvokeNode):
            path = prefix + node.node_id
            nested = (child or {}).get(path)
            if nested is None:
                raise ValueError(f"invoked Procedure at {path!r} is unavailable for binding")
            found.update(line_slots(nested, child=child, prefix=path + ".", depth=depth + 1))
    return found


class SlotNeed(_StrictLineModel):
    """One slot a Line binds: the capability version it pins, resolved where it is bound.

    ``pin`` is the slot's capability pin with its digest; ``capability`` the
    accepted version it names. ``builtin``: the capability is one core's builtin
    serves, so the slot binds only core's builtin build, by name and without the
    fit check (ruling B1).
    """

    pin: CapabilityRef
    capability: Capability
    may_truncate: bool = False
    builtin: bool = False

    @property
    def spelling(self) -> str:
        return self.pin.spelling


#: A binding across the builtin boundary (ruling B1): a builtin capability slot bound
#: to another build, or core's builtin bound to a slot naming any other capability.
LINE_BINDING_BUILTIN_MISMATCH = "cruxible.line.binding_builtin_mismatch"

#: A call whose bound operation receives Capture inputs (``capture<K>`` or
#: ``list<capture<K>>``) must commit every capture output under a CaptureContract
#: declaring ``epistemic_grade == "derived"``.
LINE_DERIVE_OUTPUT_GRADE_MISMATCH = "cruxible.line.derive_output_grade_mismatch"

#: A Procedure or Line whose Claims step extracts from a statically known
#: CaptureContract writes a ClaimType requiring captured evidence whose
#: admission policy does not admit that CaptureContract.
LINE_CLAIM_EVIDENCE_INADMISSIBLE = "cruxible.line.claim_evidence_inadmissible"


def builtin_binding_problem(
    slot: str,
    *,
    capability: str,
    builtin: bool,
    operation: DeclaredOperation,
    spelling: str,
) -> tuple[str, str] | None:
    """Ruling B1, independent of signatures: ``(code, message)`` or ``None``.

    A slot naming a capability core serves binds only an operation that serves
    that capability by name, which only core's builtin may (the registration law
    refuses a ``workspace.`` capability anywhere else). An operation serving a
    reserved capability is core's builtin, and binds no other slot. ``capability``
    is the slot's ``name@N``; ``spelling`` the offered ``build#operation``.
    """

    name = capability.rpartition("@")[0] or capability
    reserved = tuple(item for item in operation.serves if is_reserved_capability_name(item))
    if builtin and name not in operation.serves:
        return (
            LINE_BINDING_BUILTIN_MISMATCH,
            f"Slot {slot!r} names {capability}, which only core's builtin serves; "
            f"{spelling} is not core's builtin (it serves {', '.join(operation.serves)}).",
        )
    if not builtin and reserved:
        return (
            LINE_BINDING_BUILTIN_MISMATCH,
            f"Slot {slot!r} names {capability}; {spelling} is core's builtin, which "
            f"serves only {', '.join(reserved)}.",
        )
    return None


def binding_problem_repair(
    code: str, slot: str, capability: str, *, builtin: bool = False
) -> str | None:
    """The repair sentence of a slot binding refusal from :func:`judge_slot_binding`.

    ``capability`` is the slot's ``name@N``; ``builtin`` whether core serves it.
    ``None`` for a code that is not one of its refusals; the producer then names
    its own repair.
    """

    unbound = f"leave `{slot}` out of the bindings to bind it by capability"
    if code == BINDING_UNFIT:
        return binding_unfit_repair(slot, capability)
    if code == BINDING_UNDECLARED:
        return binding_undeclared_repair(slot, capability)
    if code == LINE_BINDING_BUILTIN_MISMATCH:
        name = capability.rpartition("@")[0] or capability
        if builtin:
            return f"Bind `{slot}` to core's builtin (`cruxible-builtin#{name}`), or {unbound}."
        from cruxible_client.contracts.workspace_file import (
            WORKSPACE_FILE_OPERATION,
            WORKSPACE_FILES_OPERATION,
        )

        return (
            f"Bind `{slot}` to a provider operation that serves {name}, or {unbound}; "
            f"core's builtin serves only {WORKSPACE_FILE_OPERATION} and "
            f"{WORKSPACE_FILES_OPERATION}."
        )
    return None


def with_repair(message: str, repair: str) -> str:
    """``message`` ending with its repair sentence, once."""

    return message if message.endswith(f" {repair}") else f"{message} {repair}"


class SlotCapabilityUnresolved(ValueError):
    """A slot's capability pin does not resolve where the slot is being bound."""

    code = "cruxible.procedure.slot_capability_unresolved"


def slot_needs(
    slots: Mapping[str, ProcedureSlot],
    *,
    capabilities: CapabilityLookup,
    builtin_names: frozenset[str],
) -> dict[str, SlotNeed]:
    """Each slot with its capability resolved through ``capabilities``.

    ``builtin_names`` are the capability names core's builtin serves. Raises
    :class:`SlotCapabilityUnresolved` naming the slot when its pin does not
    resolve at its digest.
    """

    found: dict[str, SlotNeed] = {}
    for name, slot in slots.items():
        capability = capabilities(slot.capability)
        if capability is None:
            raise SlotCapabilityUnresolved(
                f"slot {name!r} names capability {slot.capability.spelling}, which is not "
                "accepted here at its pinned digest"
            )
        found[name] = SlotNeed(
            pin=slot.capability,
            capability=capability,
            may_truncate=slot.may_truncate,
            builtin=slot.capability.name in builtin_names,
        )
    return found


def line_slot_needs(
    definition: ProcedureDefinition,
    *,
    capabilities: CapabilityLookup,
    builtin_names: frozenset[str],
    child: Mapping[str, ProcedureDefinition] | None = None,
) -> dict[str, SlotNeed]:
    """Every slot a Line must bind (:func:`line_slots`), its capability resolved.

    ``capabilities`` resolves each slot's pin where the slot is bound (the
    authoring tree, the candidate tree, or the admission coordinate).
    """

    return slot_needs(
        line_slots(definition, child=child),
        capabilities=capabilities,
        builtin_names=builtin_names,
    )


# -- fit of one operation to one slot (note §2.2, §2.3) ----------------------------------

#: The instance's declaration of one CaptureKind (name, decoding, layout), or ``None``.
CaptureKindLookup = Callable[[str], DeclaredCaptureKind | None]


@dataclass(frozen=True)
class BindingSide:
    """The capability side of a fit: where the slot's Contracts and kinds resolve.

    The operation side always resolves inside the bound build's own ``declares``.
    """

    contracts: ContractLookup
    capture_kinds: CaptureKindLookup


#: ``(slot, need, build, build digest, operation) -> fit``: how one operation fits one slot.
SlotFitter = Callable[[str, SlotNeed, RuntimeProvider, str, DeclaredOperation], BindingFit]


def declared_kind(kind: object) -> DeclaredCaptureKind | None:
    """An instance CaptureKind as a coverage check reads it (name, decoding, layout), or
    ``None`` when ``kind`` is not a CaptureKind. A format without a decoding or layout
    declares neither."""

    if not isinstance(kind, CaptureContractV1 | CaptureContract | NamedCaptureContract):
        return None
    return DeclaredCaptureKind(
        name=kind.identity.name,
        decoding=getattr(kind, "decoding", None),
        layout=getattr(kind, "layout", None),
    )


def _unresolved(side: FitSide, exc: FitUnresolved) -> Unfit:
    text = f"{exc.ref.spelling} (does not resolve)"
    return Unfit(
        side=side,
        path=exc.ref.name,
        problem="type",
        sender=text if exc.party == "sender" else "-",
        receiver=text if exc.party == "receiver" else "-",
    )


def slot_fit(
    need: SlotNeed,
    operation: DeclaredOperation,
    declares: ProviderDeclares | None,
    side: BindingSide,
) -> BindingFit:
    """Whether ``operation`` fits the slot ``need``: effect, truncation, then both records.

    Effects are equal; an operation that may truncate binds only a slot that
    says so; what the slot sends (the capability's ``in``) fits what the
    operation accepts, and what the operation returns fits what the capability
    expects (``out``), by :func:`record_fits`. Where both sides name
    ``capture<K>``, the producer's layout of ``K`` must cover the reader's: on
    the request the instance's kind produces and the operation's copy reads; on
    the result the reverse. ``identical`` only when both records are.
    """

    from cruxible_client.contracts.procedures.extract import layout_covers

    capability = need.capability
    if operation.effect != capability.effect:
        return EffectUnequal(capability=capability.effect, operation=operation.effect)
    if operation.may_truncate and not need.may_truncate:
        return TruncationUnfit()
    carried = declares.lookup() if declares is not None else (lambda _ref: None)

    def instance_kind(name: str) -> DeclaredCaptureKind:
        return side.capture_kinds(name) or DeclaredCaptureKind(name=name)

    def build_kind(name: str) -> DeclaredCaptureKind:
        found = declares.capture_kind(name) if declares is not None else None
        return found or DeclaredCaptureKind(name=name)

    try:
        request = record_fits(
            capability.in_,
            operation.in_,
            side.contracts,
            carried,
            side="request",
            capture_covers=lambda kind, type_fits, row_fits: layout_covers(
                instance_kind(kind), build_kind(kind), type_fits=type_fits, row_fits=row_fits
            ),
        )
    except FitUnresolved as exc:
        return _unresolved("request", exc)
    if not isinstance(request, Fits):
        return request
    try:
        result = record_fits(
            operation.out,
            capability.out,
            carried,
            side.contracts,
            side="result",
            capture_covers=lambda kind, type_fits, row_fits: layout_covers(
                build_kind(kind), instance_kind(kind), type_fits=type_fits, row_fits=row_fits
            ),
        )
    except FitUnresolved as exc:
        return _unresolved("result", exc)
    if not isinstance(result, Fits):
        return result
    same = request.fit == "identical" and result.fit == "identical"
    return Fits(fit="identical" if same else "structural")


def slot_fitter(side: BindingSide) -> SlotFitter:
    """The plain fitter over one capability side (no memo)."""

    def fit(
        slot: str,
        need: SlotNeed,
        provider: RuntimeProvider,
        build_digest: str,
        operation: DeclaredOperation,
    ) -> BindingFit:
        del slot, build_digest
        return slot_fit(need, operation, provider.declares, side)

    return fit


def operation_spelling(build: str, operation: str) -> str:
    """``<provider>#<operation>``, as binding refusals name an operation (note §2.6).

    ``build`` is the build's identity name (``<provider>/<build>``) or qualified identity.
    """

    return f"{build.removeprefix('Provider:').partition('/')[0]}#{operation}"


class SlotBindingVerdict(_StrictLineModel):
    """One binding judged against its slot: a refusal ``(code, message)``, or how it fits.

    ``fit`` is ``None`` for core's builtin, which binds by name without a fit check.
    """

    problem: tuple[str, str] | None = None
    fit: FitKind | None = None


def judge_slot_binding(
    slot: str,
    need: SlotNeed,
    provider: RuntimeProvider,
    build_digest: str,
    operation: DeclaredOperation,
    *,
    spelling: str,
    fitter: SlotFitter,
) -> SlotBindingVerdict:
    """Ruling B1 first, then ``serves``, then fit: the refusal of note §2.6, or the fit."""

    problem = builtin_binding_problem(
        slot,
        capability=need.spelling,
        builtin=need.builtin,
        operation=operation,
        spelling=spelling,
    )
    if problem is not None:
        return SlotBindingVerdict(problem=problem)
    if need.builtin:
        return SlotBindingVerdict()
    if need.pin.name not in operation.serves:
        return SlotBindingVerdict(
            problem=(
                BINDING_UNDECLARED,
                binding_undeclared_message(slot, need.spelling, spelling, operation.serves),
            )
        )
    fit = fitter(slot, need, provider, build_digest, operation)
    if not isinstance(fit, Fits):
        return SlotBindingVerdict(
            problem=(BINDING_UNFIT, binding_unfit_message(slot, need.spelling, spelling, fit))
        )
    return SlotBindingVerdict(fit=fit.fit)


def line_capture_outputs(
    definition: ProcedureDefinition,
    *,
    child: Mapping[str, ProcedureDefinition] | None = None,
) -> frozenset[str]:
    """Every capture output a Line may name an acquisition rule for.

    The Procedure's own are ``<alias>.<field>``; an invoked child's are keyed
    ``<invoke node path>.<alias>.<field>`` (``child`` maps each invoke node
    path to the definition it invokes, as for :func:`line_slots`).
    """

    from cruxible_client.contracts.procedures.artifacts import acquisition_keys

    found = set(acquisition_keys(definition))
    for path, nested in (child or {}).items():
        found.update(f"{path}.{key}" for key in acquisition_keys(nested))
    return frozenset(found)


def line_requested_rung(line: LineSpec) -> Literal[1, 2, 3]:
    """The internal ordering value of what a Line asks to do."""

    return AUTHORITY_RUNG[line.max_authority]


_LINE_SPEC_ADAPTER: TypeAdapter[LineSpec] = TypeAdapter(LineSpec)


def line_spec_path(name: str) -> str:
    if not _LINE_NAME_RE.fullmatch(name):
        raise path_addressable_refusal(
            LineSpecFormatError,
            code="cruxible.line.identity_invalid",
            kind="Line",
            value=name,
            pattern=_LINE_NAME_RE.pattern,
        )
    return f"lines/{name}.json"


def render_line_spec(line: LineSpec) -> bytes:
    return pretty_canonical_bytes(line.model_dump(mode="json"))


def parse_line_spec(
    content: bytes,
    *,
    path: str,
) -> LineSpec:
    try:
        line = _LINE_SPEC_ADAPTER.validate_python(json.loads(content))
    except (UnicodeDecodeError, ValueError) as exc:
        raise LineSpecFormatError("LineSpec failed strict versioned validation") from exc
    if line_spec_path(line.identity.name) != path:
        raise LineSpecFormatError("LineSpec identity/path disagreement")
    if render_line_spec(line) != content:
        raise LineSpecFormatError("LineSpec is not in canonical wire form")
    return line


def line_spec_digest(line: LineSpec) -> ArtifactDigest:
    return typed_digest(
        ArtifactDigest,
        "playbill-envelope-v1",
        line.model_dump(mode="json"),
    )


LINE_IDENTITY_DIGEST_DOMAIN = "playbill-line-journal-partition-v1"


def line_identity_digest(identity: ArtifactIdentity) -> str:
    """Return the stable journal-partition identity of one Line."""

    if identity.kind != "Line":
        raise ValueError("Line identity digest requires kind Line")
    return typed_digest(
        ArtifactDigest,
        LINE_IDENTITY_DIGEST_DOMAIN,
        {"line_identity": identity.model_dump(mode="json")},
    ).tagged


class AcceptedLineSpec(_StrictLineModel):
    path: str
    line: LineSpec
    artifact_digest: str

    @model_validator(mode="after")
    def _binding(self) -> "AcceptedLineSpec":
        if self.path != line_spec_path(self.line.identity.name):
            raise ValueError("accepted LineSpec path does not reproduce")
        if self.artifact_digest != line_spec_digest(self.line).tagged:
            raise ValueError("accepted LineSpec digest does not reproduce")
        return self


class LineSpecLawResult(_StrictLineModel):
    verdict: Literal["accepted", "refused"]
    artifact_digest: str | None = None
    required_tier: PermissionTier | None = None
    approval_scope: tuple[str, ...] = ()
    diagnostics: tuple[CompilerDiagnostic, ...] = ()


def _refusal(code: str, message: str, *, path: str) -> LineSpecLawResult:
    return LineSpecLawResult(
        verdict="refused",
        diagnostics=(
            CompilerDiagnostic(
                code=code,
                severity="error",
                message=message,
                subject=SemanticAddress.whole_artifact(path),
            ),
        ),
    )


def evaluate_line_spec_law(
    line: LineSpec,
    *,
    path: str,
    procedure: AcceptedProcedure,
    predecessor: AcceptedLineSpec | None,
    slots: Mapping[str, SlotNeed] | None = None,
    providers: Mapping[str, AcceptedProvider] | None = None,
    fitter: SlotFitter | None = None,
    capture_outputs: frozenset[str] | None = None,
    contracts: Callable[[ContractRef], Contract | None] | None = None,
    enum_members: EnumResolver | None = None,
    capture_contracts: Callable[[str], CaptureContractAny | None] | None = None,
    child_definitions: Mapping[str, ProcedureDefinition] | None = None,
    by_name: bool = True,
) -> LineSpecLawResult:
    """The Line law.

    ``procedure`` is the exact accepted version the Line pins. ``slots`` is
    every slot the Line must bind (:func:`line_slot_needs`), ``providers`` the
    accepted builds by qualified identity, and ``fitter`` how a bound operation
    fits its slot (:func:`slot_fitter` over the capability side's Contracts and
    kinds; required when a slot is not core's builtin). ``capture_outputs``
    is every capture output the Line may name a rule for, invoked children's
    included (:func:`line_capture_outputs`); omitted, the Procedure's own.
    ``contracts`` reads governed Contracts at the coordinate: the Line's
    parameters (over the defaults) are checked against the Procedure's params
    Contract with it, and the empty Line-run input against its input Contract.
    """

    del by_name
    if path != line_spec_path(line.identity.name):
        return _refusal(
            "cruxible.line.path_mismatch", "Line identity/path disagreement.", path=path
        )
    if (
        line.procedure.target != procedure.procedure.identity
        or line.procedure.artifact_digest != procedure.artifact_digest
    ):
        return _refusal(
            "cruxible.line.procedure_pin_mismatch",
            "The Line does not pin the supplied accepted Procedure version.",
            path=path,
        )
    definition = procedure.procedure.definition
    trigger_problem = validate_trigger_input(line, procedure)
    if trigger_problem is not None:
        code = (
            "cruxible.line.trigger_target_ambiguous"
            if trigger_problem.startswith("trigger_target_ambiguous")
            else "cruxible.line.trigger_input_mismatch"
        )
        return _refusal(code, trigger_problem, path=path)
    from cruxible_client.contracts.procedures.contracts import (
        AcceptedProcedureContractValidator,
        ProcedureContractValidationError,
        validate_line_parameters,
    )

    if contracts is not None:
        try:
            validate_line_parameters(
                AcceptedProcedureContractValidator(contracts, enum_members),
                definition,
                line.parameters,
            )
        except ProcedureContractValidationError as exc:
            return _refusal("cruxible.line.parameters_invalid", str(exc), path=path)
    binding_problem = line_binding_problem(
        line.bindings,
        slots=_law_slots(slots, definition),
        providers=providers or {},
        fitter=fitter,
    )
    if binding_problem is not None:
        return _refusal(binding_problem[0], binding_problem[1], path=path)
    if capture_contracts is not None and line.lifecycle.state == "live":
        providers_map = providers or {}

        def _law_build(qualified: str, digest: str) -> RuntimeProvider | None:
            found = providers_map.get(qualified)
            if (
                found is None
                or found.artifact_digest != digest
                or not is_runtime_provider(found.provider)
            ):
                return None
            return found.provider

        grade_problem = line_derive_output_grade_problem(
            definition,
            line.bindings,
            builds=_law_build,
            capture_contracts=capture_contracts,
            child=child_definitions,
        )
        if grade_problem is not None:
            code, message, required_change = grade_problem
            return _refusal(code, with_repair(message, required_change), path=path)
    known = line_capture_outputs(definition) if capture_outputs is None else capture_outputs
    unknown_keys = sorted(set(line.acquisition) - known)
    if unknown_keys:
        return _refusal(
            "cruxible.line.acquisition_unknown_source",
            "Line acquisition names no capture output (<alias>.<field>, or an invoked "
            f"child's <invoke node path>.<alias>.<field>) of its Procedure: {unknown_keys}.",
            path=path,
        )
    if line_requested_rung(line) > definition.terminal_capability:
        return _refusal(
            "cruxible.line.rung_exceeds_procedure_cap",
            "The Line's max_authority exceeds what its Procedure's terminals can do.",
            path=path,
        )
    widened = line.budgets.widened(definition.hard_caps)
    if widened:
        return _refusal(
            "cruxible.line.budget_exceeds_procedure_cap",
            "The Line's operating budget exceeds its Procedure's hard caps: "
            + ", ".join(widened)
            + ".",
            path=path,
        )
    if predecessor is None:
        if line.lifecycle.predecessor_digest is not None or line.occurrence_epoch != 1:
            return _refusal(
                "cruxible.line.invalid_genesis",
                "Line genesis requires epoch 1 and no predecessor digest.",
                path=path,
            )
    else:
        if line.identity != predecessor.line.identity:
            return _refusal(
                "cruxible.line.stable_identity_changed",
                "Line successor must retain stable identity.",
                path=path,
            )
        if line.lifecycle.predecessor_digest != predecessor.artifact_digest:
            return _refusal(
                "cruxible.line.predecessor_mismatch",
                "Line successor does not pin its exact predecessor.",
                path=path,
            )

        def event_key(value: CaptureEventNameSelector | None) -> object:
            return (
                None if value is None else (value.capture_contract_identity, value.logical_sources)
            )

        acceptance_changed = (line.trigger_input, event_key(line.trigger_event)) != (
            predecessor.line.trigger_input,
            event_key(predecessor.line.trigger_event),
        )
        expected_epoch = predecessor.line.occurrence_epoch + (1 if acceptance_changed else 0)
        if line.occurrence_epoch != expected_epoch:
            return _refusal(
                "cruxible.line.occurrence_epoch_mismatch",
                "Line occurrence epoch must advance exactly when trigger semantics change.",
                path=path,
            )
    return LineSpecLawResult(
        verdict="accepted",
        artifact_digest=line_spec_digest(line).tagged,
        required_tier="governed_write",
        approval_scope=(),
    )


def _law_slots(
    slots: Mapping[str, SlotNeed] | None, definition: ProcedureDefinition
) -> Mapping[str, SlotNeed]:
    """The slots the law checks: as given, or none for a Procedure that declares none.

    A slot's capability resolves only where the caller binds it
    (:func:`line_slot_needs`); omitting ``slots`` is valid only for a Procedure
    with no slots.
    """

    if slots is not None:
        return slots
    if definition.slots:
        raise ValueError("a Line over a slotted Procedure is judged with its slot needs")
    return {}


def bound_operation_of(
    binding: LineBinding, providers: Mapping[str, AcceptedProvider]
) -> DeclaredOperation | None:
    """The exact operation a binding names, or ``None`` if its build is not accepted live."""

    accepted = providers.get(binding.build.target.qualified)
    if (
        accepted is None
        or accepted.artifact_digest != binding.build.artifact_digest
        or not is_runtime_provider(accepted.provider)
        or accepted.provider.lifecycle.state != "live"
    ):
        return None
    return next(
        (item for item in accepted.provider.operations if item.name == binding.operation), None
    )


def line_binding_problem(
    bindings: Mapping[str, LineBinding],
    *,
    slots: Mapping[str, SlotNeed],
    providers: Mapping[str, AcceptedProvider],
    fitter: SlotFitter | None = None,
) -> tuple[str, str] | None:
    """Every slot is bound to a live build's operation that serves its capability and fits.

    Ruling B1 first; then the operation must name the slot's capability in
    ``serves`` (``binding_undeclared``) and fit it (``binding_unfit``).
    """

    missing = sorted(set(slots) - set(bindings))
    if missing:
        return (
            "cruxible.line.slot_unbound",
            f"Line leaves slots unbound: {missing}; bind each to a build#operation.",
        )
    extra = sorted(set(bindings) - set(slots))
    if extra:
        return (
            "cruxible.procedure.slot_undeclared",
            f"Unknown slots: {extra}; declared slots: {sorted(slots)}.",
        )
    for key, binding in bindings.items():
        operation = bound_operation_of(binding, providers)
        if operation is None:
            return (
                "cruxible.line.binding_unavailable",
                f"Slot {key!r} binds {binding.spelling}, which is not a live accepted "
                "build operation at that exact digest.",
            )
        need = slots[key]
        provider = providers[binding.build.target.qualified].provider
        assert is_runtime_provider(provider)
        verdict = judge_slot_binding(
            key,
            need,
            provider,
            binding.build.artifact_digest,
            operation,
            spelling=operation_spelling(binding.build.target.name, binding.operation),
            fitter=fitter or _no_fit,
        )
        if verdict.problem is not None:
            code, message = verdict.problem
            repair = binding_problem_repair(code, key, need.spelling, builtin=need.builtin)
            return (code, message if repair is None else with_repair(message, repair))
        secret_problem = binding_secret_problem(key, binding, operation, builtin=need.builtin)
        if secret_problem is not None:
            return secret_problem
    return None


def binding_secret_problem(
    slot: str,
    binding: LineBinding,
    operation: DeclaredOperation,
    *,
    builtin: bool,
) -> tuple[str, str] | None:
    if builtin and binding.secrets:
        return (
            "cruxible.line.secret_slot_undeclared",
            f"Slot {slot!r} binds core builtin {binding.spelling}, which declares no secret slots.",
        )
    declared = {item.name: item for item in operation.secrets}
    extra = sorted(set(binding.secrets) - set(declared))
    if extra:
        return (
            "cruxible.line.secret_slot_undeclared",
            f"Slot {slot!r} ({binding.spelling}) binds undeclared secret slot(s): {extra}; "
            f"declared: {sorted(declared)}.",
        )
    missing = sorted(
        name for name, spec in declared.items() if spec.required and name not in binding.secrets
    )
    if missing:
        return (
            "cruxible.line.secret_slot_unbound",
            f"Slot {slot!r} ({binding.spelling}) leaves required secret slot(s) unbound: "
            f"{missing}; bind each to a logical realm/name secret reference.",
        )
    return None


def line_derive_output_grade_problem(
    definition: ProcedureDefinition,
    bindings: Mapping[str, LineBinding],
    *,
    builds: Callable[[str, str], RuntimeProvider | None],
    capture_contracts: Callable[[str], CaptureContractAny | None],
    child: Mapping[str, ProcedureDefinition] | None = None,
) -> tuple[str, str, str] | None:
    """Refuse any call taking Capture inputs whose capture outputs lack ``grade: derived``.

    Returns ``(code, message, required_change)`` for the first violation, or ``None``.

    Only calls whose bound operation's ``in`` Contract declares top-level
    ``capture<K>`` or ``list<capture<K>>`` inputs are derive calls; ordinary
    operations with scalar inputs/results, pure computations without Capture
    inputs, workspace builtins, and external fetches are unaffected.
    """

    from cruxible_client.contracts.procedures.nodes import CallNode, RepeatNode

    graphs: list[tuple[str, ProcedureDefinition]] = [("", definition)]
    for invoke_path, nested in sorted((child or {}).items()):
        graphs.append((f"{invoke_path}.", nested))
    for prefix, graph in graphs:
        for node in graph.nodes:
            usages: list[tuple[str, str, Mapping[str, object]]] = []
            if isinstance(node, CallNode):
                usages.append((prefix + node.slot, prefix + node.node_id, node.captures))
            elif isinstance(node, RepeatNode):
                for body in node.body:
                    if body.operation == "call" and body.slot is not None:
                        usages.append(
                            (prefix + body.slot, f"{prefix}{node.node_id}.{body.node_id}", {})
                        )
            for slot_key, node_label, captures in usages:
                binding = bindings.get(slot_key)
                if binding is None:
                    continue
                provider = builds(binding.build.target.qualified, binding.build.artifact_digest)
                if provider is None or provider.declares is None:
                    continue
                operation = next(
                    (item for item in provider.operations if item.name == binding.operation),
                    None,
                )
                if operation is None:
                    continue
                in_contract = provider.declares.lookup()(operation.in_)
                if in_contract is None:
                    continue
                input_fields = tuple(name for name, _kind in capture_fields(in_contract)) + tuple(
                    name for name, _kind, _cap in capture_list_fields(in_contract)
                )
                if not input_fields:
                    continue
                spelling = operation_spelling(binding.build.target.name, binding.operation)
                if not captures:
                    listed_inputs = ", ".join(sorted(input_fields))
                    return (
                        LINE_DERIVE_OUTPUT_GRADE_MISMATCH,
                        f"Slot `{slot_key}` ({spelling}) receives Capture input(s) "
                        f"({listed_inputs}) at call {node_label!r}, so the call must produce at "
                        "least one Capture output whose CaptureContract declares "
                        "epistemic_grade 'derived', but this call declares no capture outputs.",
                        f"Declare a capture<K> (or list<capture<K>>) output on call "
                        f"{node_label!r} pinned to a CaptureContract with grade: derived, or bind "
                        f"`{slot_key}` to an operation that does not take Capture inputs.",
                    )
                for field, ref in sorted(captures.items()):
                    target_name = getattr(getattr(ref, "target", None), "name", None)
                    if not isinstance(target_name, str):
                        continue
                    contract = capture_contracts(target_name)
                    if contract is None:
                        continue
                    actual_grade = contract.epistemic_grade
                    if actual_grade != "derived":
                        return (
                            LINE_DERIVE_OUTPUT_GRADE_MISMATCH,
                            f"Slot `{slot_key}` ({spelling}) receives Capture inputs at call "
                            f"{node_label!r}, so capture output field {field!r} "
                            f"(CaptureContract {target_name!r}) must declare epistemic_grade "
                            f"'derived', but declares {actual_grade!r}.",
                            f"Author a CaptureContract with grade: derived (epistemic_grade is "
                            f"immutable on {target_name!r}) and point call {node_label!r} "
                            f"captures.{field} at it, or bind `{slot_key}` to an operation that "
                            "does not take Capture inputs.",
                        )
    return None


def procedure_derive_output_grade_problem(
    definition: ProcedureDefinition,
    *,
    capabilities: Callable[[CapabilityRef], Capability | None],
    contracts: Callable[[ContractRef], Contract | None],
    capture_contracts: Callable[[str], CaptureContractAny | None],
) -> tuple[str, str, str, str] | None:
    """Refuse any Procedure call taking Capture inputs whose capture output lacks ``derived`` grade.

    Returns ``(code, node_id, message, required_change)`` for the first violation,
    or ``None``. Runs at Procedure prepare/preview and Line lowering even before a
    provider is bound to the slot, distinguishing invalid definitions from
    unfilled slots.
    """

    from cruxible_client.contracts.procedures.nodes import CallNode

    for node in definition.nodes:
        if not isinstance(node, CallNode):
            continue
        slot = definition.slots.get(node.slot)
        if slot is None:
            continue
        capability = capabilities(slot.capability)
        if capability is None:
            continue
        in_contract = contracts(capability.in_)
        if in_contract is None:
            continue
        input_fields = tuple(name for name, _kind in capture_fields(in_contract)) + tuple(
            name for name, _kind, _cap in capture_list_fields(in_contract)
        )
        if not input_fields:
            continue
        if not node.captures:
            listed = ", ".join(sorted(input_fields))
            return (
                LINE_DERIVE_OUTPUT_GRADE_MISMATCH,
                node.node_id,
                f"Call {node.node_id!r} (slot `{node.slot}`, capability "
                f"{capability.ref.spelling}) receives Capture input(s) ({listed}), so it must "
                "produce at least one Capture output whose CaptureContract declares "
                "epistemic_grade 'derived', but this call declares no capture outputs.",
                f"Declare a capture<K> (or list<capture<K>>) output on call {node.node_id!r} "
                "pinned to a CaptureContract with grade: derived.",
            )
        for field, ref in sorted(node.captures.items()):
            target_name = getattr(getattr(ref, "target", None), "name", None)
            if not isinstance(target_name, str):
                continue
            contract = capture_contracts(target_name)
            if contract is None:
                continue
            if contract.epistemic_grade != "derived":
                return (
                    LINE_DERIVE_OUTPUT_GRADE_MISMATCH,
                    node.node_id,
                    f"Call {node.node_id!r} (slot `{node.slot}`, capability "
                    f"{capability.ref.spelling}) receives Capture inputs, so capture output "
                    f"field {field!r} (CaptureContract {target_name!r}) must declare "
                    f"epistemic_grade 'derived', but declares {contract.epistemic_grade!r}.",
                    f"Author a CaptureContract with grade: derived (epistemic_grade is immutable "
                    f"on {target_name!r}) and point call {node.node_id!r} captures.{field} at it.",
                )
    return None


def _claims_source_capture_contract_name(
    definition: ProcedureDefinition,
    for_each: object,
    *,
    contracts: Callable[[ContractRef], Contract | None] | None = None,
) -> str | None:
    """Resolve the CaptureContract name extracted by ``for_each``, if statically known."""

    from cruxible_client.contracts.procedures.layout_extract import LayoutExtractNode
    from cruxible_client.contracts.procedures.nodes import CallNode, ReadNode, TransformNode
    from cruxible_client.contracts.shapes import ANY_CAPTURE_KIND, CaptureType, ListType

    aliases = {getattr(n, "as_", None): n for n in definition.nodes}
    ref: object = for_each
    seen: set[str] = set()
    extract_node: LayoutExtractNode | None = None
    while isinstance(ref, str) and ref.startswith("$steps."):
        parts = ref.split(".")
        if len(parts) < 2 or parts[1] in seen:
            break
        seen.add(parts[1])
        producer = aliases.get(parts[1])
        if isinstance(producer, LayoutExtractNode):
            extract_node = producer
            break
        if isinstance(producer, TransformNode):
            ref = getattr(producer.spec, "input", None)
            continue
        break
    if extract_node is None:
        return None
    capture_ref = extract_node.capture
    if isinstance(capture_ref, str) and capture_ref.startswith("$steps."):
        parts = capture_ref.split(".")
        if len(parts) == 3:
            producer_node = aliases.get(parts[1])
            if isinstance(producer_node, CallNode):
                bound = producer_node.captures.get(parts[2])
                target_name = getattr(getattr(bound, "target", None), "name", None)
                if isinstance(target_name, str):
                    return target_name
            elif (
                isinstance(producer_node, ReadNode)
                and producer_node.reads_source
                and parts[2] == "capture"
                and producer_node.capture_contract is not None
            ):
                return producer_node.capture_contract.target.name
    if (
        isinstance(capture_ref, str)
        and capture_ref.startswith("$input.")
        and contracts is not None
        and definition.contract_in is not None
    ):
        parts = capture_ref.split(".")
        if len(parts) == 2:
            from cruxible_client.contracts.shapes import contract_ref_for_identity

            in_contract = contracts(contract_ref_for_identity(definition.contract_in.target))
            if in_contract is not None and parts[1] in in_contract.fields:
                ftype = in_contract.fields[parts[1]].type
                if isinstance(ftype, ListType):
                    ftype = ftype.item
                if isinstance(ftype, CaptureType) and ftype.capture_kind != ANY_CAPTURE_KIND:
                    return ftype.capture_kind
    return None


def claims_evidence_admission_problems(
    definition: ProcedureDefinition,
    *,
    claim_types: Callable[[str], object | None],
    capture_contracts: Callable[[str], CaptureContractAny | None],
    contracts: Callable[[ContractRef], Contract | None] | None = None,
) -> tuple[tuple[str, str, str, str], ...]:
    """Return every Claim template whose target ClaimType refuses its extracted CaptureContract.

    Each entry is ``(code, node_id, element, message_with_repair)`` when a
    ``ClaimsNode`` extracts from a statically known ``CaptureContract`` and writes
    a ``ClaimType`` with ``evidence_requirement == 'captured'`` whose
    ``evidence_admission_policy`` does not admit that ``CaptureContract`` for the
    written role.
    """

    from cruxible_client.contracts.claim_types import ClaimType, effective_evidence_requirement
    from cruxible_client.contracts.procedures.claims import ClaimsNode

    problems: list[tuple[str, str, str, str]] = []
    for node in definition.nodes:
        if not isinstance(node, ClaimsNode):
            continue
        for group in node.target_groups():
            cc_name = _claims_source_capture_contract_name(
                definition, group.for_each, contracts=contracts
            )
            if cc_name is None:
                continue
            cc = capture_contracts(cc_name)
            if cc is None:
                continue
            cc_qualified = cc.identity.qualified
            cc_shape = getattr(cc, "shape", None)
            elem_prefix = f"groups.{group.name}." if node.is_grouped else ""
            for position, mapping in enumerate(group.claims):
                ct_name = mapping.claim_type.target.name
                ct = claim_types(ct_name)
                if not isinstance(ct, ClaimType):
                    continue
                if effective_evidence_requirement(ct) != "captured":
                    continue
                role = mapping.role or ct.default_role
                admitted = any(
                    role in rule.claim_roles
                    and rule.names_capture_contract(identity=cc_qualified, shape=cc_shape)
                    for rule in ct.evidence_admission_policy.rules
                )
                if not admitted:
                    problems.append(
                        (
                            LINE_CLAIM_EVIDENCE_INADMISSIBLE,
                            node.node_id,
                            f"{elem_prefix}claims[{position}].claim_type",
                            f"ClaimType {ct.predicate!r} (role {role!r}) requires captured "
                            f"evidence and does not admit CaptureContract {cc.identity.name!r} "
                            f"produced for claims step {node.node_id!r}. Add CaptureContract "
                            f"{cc.identity.name!r} to {ct.predicate!r}'s evidence admission "
                            "rules, or extract from an admitted CaptureContract.",
                        )
                    )
    return tuple(problems)


_binding_secret_problem = binding_secret_problem


def _no_fit(
    slot: str,
    need: SlotNeed,
    provider: RuntimeProvider,
    build_digest: str,
    operation: DeclaredOperation,
) -> BindingFit:
    raise ValueError("a Line binding a provider slot is judged with a fitter")


__all__ = [
    "AUTHORITY_RUNG",
    "EphemeralLineSpec",
    "LineBudgets",
    "LineBudgetsInput",
    "caps_line_budgets",
    "bound_operation_of",
    "ephemeral_line_spec_digest",
    "LINE_BINDING_BUILTIN_MISMATCH",
    "LINE_CLAIM_EVIDENCE_INADMISSIBLE",
    "LINE_DERIVE_OUTPUT_GRADE_MISMATCH",
    "BindingSide",
    "CaptureKindLookup",
    "SlotBindingVerdict",
    "SlotFitter",
    "SlotNeed",
    "binding_problem_repair",
    "binding_secret_problem",
    "builtin_binding_problem",
    "claims_evidence_admission_problems",
    "declared_kind",
    "judge_slot_binding",
    "line_binding_problem",
    "line_derive_output_grade_problem",
    "line_slot_needs",
    "line_slots",
    "operation_spelling",
    "procedure_derive_output_grade_problem",
    "slot_fit",
    "slot_fitter",
    "slot_needs",
    "with_repair",
    "SlotCapabilityUnresolved",
    "AcceptedLineSpec",
    "LineAuthority",
    "LineSpec",
    "LineSpecFormatError",
    "LineSpecLawResult",
    "RUNG_AUTHORITY",
    "evaluate_line_spec_law",
    "line_identity_digest",
    "line_requested_rung",
    "line_spec_digest",
    "line_spec_path",
    "parse_line_spec",
    "render_line_spec",
]
