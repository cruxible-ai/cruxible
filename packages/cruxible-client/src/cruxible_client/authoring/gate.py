"""Plain annotated ``@cx.gate(...)`` / ``@gate(...)`` decorator and ``NeedsReview``.

Derives input, accepted-state read, output ``PipelineTarget``, and declared
domain refusal contracts directly from standard Python type annotations on a
plain deterministic function, and compiles down onto the existing rev-77
declarative ``PipelineDraft`` / ``Line`` / ``ProcedureMandate`` machinery.

When updating an already-accepted gate inside ``tx.gate(fn, ...)``, succession
folds Procedure update + Line carry / provider move + scope-preserving settle
Mandate renewal into ONE atomic proposal (T-S4).
"""

from __future__ import annotations

import inspect
import types
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import (
    TYPE_CHECKING,
    Any,
    Generic,
    Literal,
    ParamSpec,
    TypeVar,
    Union,
    cast,
    get_args,
    get_origin,
    get_type_hints,
)

from cruxible_client.authoring.pipeline import (
    ClaimRoleName,
    FilePipelineInput,
    PipelineDraft,
    PipelineError,
    PipelineFieldSpec,
    PipelineInput,
    PipelineKeyPartSpec,
    PipelineRefusalSpec,
    PipelineTarget,
    SourcePipelineInput,
    StatePipelineInput,
    _default_record_set_name,
    _format_expires,
    build_pipeline_target,
)
from cruxible_client.authoring.schema import Subject, to_wire_claim_value
from cruxible_client.contracts.authoring.inputs import (
    CapabilityInput,
    CaptureContractInput,
    ClaimTypeInput,
    ClaimTypeSuccessionInput,
    ContractFieldInput,
    ContractInput,
    LineInput,
    ProcedureInput,
    ProcedureMandateInput,
    SubjectKindInput,
    TriggerInput,
)
from cruxible_client.contracts.authoring.models import (
    AuthoringTriggerSchedule,
    MandateScopeAuthoring,
)
from cruxible_client.contracts.claim_types import ClaimType, EvidenceRequirement
from cruxible_client.contracts.gate_outcome import GateOutcome
from cruxible_client.contracts.get_reads import GetRequest
from cruxible_client.contracts.orient import OrientSubjectKind
from cruxible_client.contracts.procedures.line_specs import LineFindings
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.shapes import render_type
from cruxible_client.contracts.write import WriteDefinitionInput

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cruxible_client.authoring.sdk import Cruxible
    from cruxible_client.authoring.sdk_types import ClaimRole

P = ParamSpec("P")
R = TypeVar("R")
GateMandateMode = Literal["settle", "propose", "none"]


class NeedsReview(Exception):
    """Raised by a deterministic gate function to emit ``GateOutcome.review_required``."""

    def __init__(
        self,
        reason: str,
        *,
        code: str = "needs_review",
        affected_identities: Sequence[str] = (),
        repair: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        if not reason or not reason.strip():
            raise ValueError("NeedsReview requires a non-empty reason")
        self.reason = reason
        self.code = code
        self.affected_identities = tuple(str(item) for item in affected_identities)
        self.repair = repair
        self.details = dict(details) if details is not None else {}
        super().__init__(f"{code}: {reason}")

    def to_gate_outcome(self) -> GateOutcome:
        """Convert this declared domain refusal into a canonical ``GateOutcome``."""
        return GateOutcome(
            status="review_required",
            cause="declared_domain_refusal",
            code=self.code,
            message=self.reason,
            affected_identities=self.affected_identities,
            repair=self.repair,
            retryable=False,
        )


@dataclass(frozen=True)
class GateParamContract:
    """One input parameter inspected from a ``@gate`` function's signature."""

    name: str
    kind: Literal["input", "state"]
    annotation: Any
    subject_model: type[Subject] | None = None


@dataclass(frozen=True)
class GateSpec:
    """Derived static contract summary for a ``@gate`` function."""

    name: str
    params: tuple[GateParamContract, ...]
    outputs: tuple[type[Subject], ...]
    mandate: GateMandateMode
    refusal_codes: tuple[str, ...]
    description: str


def _is_union(origin: Any) -> bool:
    return origin is Union or origin is types.UnionType


def _is_subject_type(obj: Any) -> bool:
    return isinstance(obj, type) and issubclass(obj, Subject) and obj is not Subject


def _extract_subject_models(annotation: Any, *, label: str) -> tuple[type[Subject], ...]:
    origin = get_origin(annotation)
    inner = annotation
    if origin in (list, tuple, Sequence) or (
        isinstance(origin, type) and issubclass(origin, Sequence) and origin is not str
    ):
        args = get_args(annotation)
        if not args:
            raise PipelineError(
                f"{label}: parameterized sequence annotation required (list[Model])"
            )
        inner = args[0]

    inner_origin = get_origin(inner)
    members = get_args(inner) if _is_union(inner_origin) else (inner,)
    models: list[type[Subject]] = []
    for member in members:
        if member is type(None):
            continue
        if not _is_subject_type(member):
            raise PipelineError(
                f"{label}: expected Subject subclass (or list[ModelA | ModelB]), got {member!r}"
            )
        if member not in models:
            models.append(member)
    if not models:
        raise PipelineError(f"{label}: return annotation must name at least one Subject subclass")
    return tuple(models)


def _inspect_gate_signature(
    fn: Callable[..., Any], *, name: str
) -> tuple[
    tuple[GateParamContract, ...],
    tuple[type[Subject], ...],
]:
    from cruxible_client.authoring.schema import _REGISTERED_MODELS_BY_NAME

    fn_globals = getattr(fn, "__globals__", None)
    localns: dict[str, Any] = dict(_REGISTERED_MODELS_BY_NAME)
    if isinstance(fn_globals, Mapping):
        localns.update(fn_globals)
    try:
        hints = get_type_hints(fn, globalns=fn_globals, localns=localns, include_extras=True)
    except NameError as exc:
        raise PipelineError(f"gate {name!r}: unresolved type annotation: {exc}") from exc

    sig = inspect.signature(fn)
    params: list[GateParamContract] = []
    for param_name, param in sig.parameters.items():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            raise PipelineError(
                f"gate {name!r}: parameter {param_name!r} cannot be *args or **kwargs"
            )
        ann = hints.get(param_name, dict[str, Any])
        origin = get_origin(ann)
        subject_model: type[Subject] | None = None
        if _is_subject_type(ann):
            subject_model = ann
        elif origin in (list, tuple, Sequence):
            args = get_args(ann)
            if args and _is_subject_type(args[0]):
                subject_model = args[0]
        params.append(
            GateParamContract(
                name=param_name,
                kind="state" if subject_model is not None else "input",
                annotation=ann,
                subject_model=subject_model,
            )
        )

    ret_ann = hints.get("return")
    if ret_ann is None:
        raise PipelineError(
            f"gate {name!r}: return annotation is required (for example '-> list[Advisory]')"
        )
    outputs = _extract_subject_models(ret_ann, label=f"gate {name!r} return")
    return tuple(params), outputs


def _head_coord(cx: Cruxible) -> AcceptedCoordinate:
    pinned = getattr(cx, "_pinned_coordinate", None)
    if isinstance(pinned, AcceptedCoordinate):
        return pinned
    head = cx._client.head(cx._instance_id).coordinate
    return AcceptedCoordinate.model_validate(head.model_dump(mode="json"))


def _role_str(raw: object) -> ClaimRoleName:
    val = raw.value if isinstance(raw, Enum) else str(raw)
    if val not in ("normative", "observation", "environment_binding", "derivation"):
        raise PipelineError(f"unsupported claim role {raw!r}")
    return cast(ClaimRoleName, val)


def _fetch_kind_and_types(
    cx: Cruxible,
    kind: str,
    *,
    coordinate: AcceptedCoordinate,
    pending_definitions: Sequence[WriteDefinitionInput] = (),
) -> tuple[OrientSubjectKind | None, dict[str, ClaimType]]:
    from cruxible_client.contracts import ORIENT_MAX_LIMIT

    sk_info: OrientSubjectKind | None = None
    claim_types: dict[str, ClaimType] = {}

    for defn in pending_definitions:
        if isinstance(defn, SubjectKindInput) and defn.name == kind and not defn.retire:
            sk_info = OrientSubjectKind(
                kind=defn.name,
                rule="minted" if defn.minted else "keys",
                keys=tuple(defn.keys),
            )
        elif isinstance(defn, ClaimTypeInput):
            ct = defn.claim_type
            if kind in ct.allowed_subject_kinds and ct.lifecycle.state == "live":
                claim_types[ct.predicate] = ct
        elif isinstance(defn, ClaimTypeSuccessionInput):
            ct = defn.successor
            if kind in ct.allowed_subject_kinds and ct.lifecycle.state == "live":
                claim_types[ct.predicate] = ct

    if sk_info is None:
        cursor: str | None = None
        while True:
            page = cx._client.orient(
                cx._instance_id,
                section="subject_kinds",
                limit=ORIENT_MAX_LIMIT,
                cursor=cursor,
                at=coordinate,
                surface="sdk",
            )
            for row in page.subject_kinds or ():
                if row.kind == kind:
                    sk_info = row
                    break
            if sk_info is not None or not page.truncated or page.next_cursor is None:
                break
            cursor = page.next_cursor

    predicates_to_read: list[str] = []
    cursor = None
    while True:
        page = cx._client.orient(
            cx._instance_id,
            section="claim_types",
            limit=ORIENT_MAX_LIMIT,
            cursor=cursor,
            at=coordinate,
            surface="sdk",
        )
        for ct_row in page.claim_types or ():
            if ct_row.predicate in claim_types:
                continue
            if ct_row.predicate.startswith(f"{kind}.") or (
                sk_info is not None and ct_row.predicate in sk_info.keys
            ):
                predicates_to_read.append(ct_row.predicate)
        if not page.truncated or page.next_cursor is None:
            break
        cursor = page.next_cursor

    for pred in sorted(set(predicates_to_read)):
        got = cx._client.get(
            cx._instance_id,
            request=GetRequest(
                ref=f"ClaimType:{pred}",
                detail="proof",
                at=coordinate.git_oid,
                surface="sdk",
            ),
        )
        proof = got.proof
        if isinstance(proof, Mapping) and isinstance(proof.get("envelope"), Mapping):
            ct = ClaimType.model_validate(proof["envelope"])
            if kind in ct.allowed_subject_kinds and ct.lifecycle.state == "live":
                claim_types[ct.predicate] = ct

    return sk_info, claim_types


def build_subject_pipeline_target(
    cx: Cruxible,
    model_or_kind: type[Subject] | str,
    *,
    fields: Sequence[str] | Mapping[str, str] | None = None,
    create: Literal["never", "if_absent"] = "if_absent",
    role: ClaimRole | ClaimRoleName | None = None,
    replaces: Sequence[ClaimRole | ClaimRoleName] | None = None,
    key: Mapping[str, str] | None = None,
    records: str | None = None,
    pending_definitions: Sequence[WriteDefinitionInput] = (),
) -> PipelineTarget:
    """Build a canonical ``PipelineTarget`` from a ``Subject`` class or accepted kind name.

    Replaces ``w.<kind>.emit(...)`` on the clean-cut surface.
    """
    coord = _head_coord(cx)
    is_model = _is_subject_type(model_or_kind)
    model: type[Subject] | None
    if is_model:
        model = cast(type[Subject], model_or_kind)
        kind = model.subject_kind()
        schema_fields = model.subject_fields()
    elif isinstance(model_or_kind, str):
        model = None
        kind = model_or_kind
        schema_fields = {}
    else:
        raise TypeError(f"target expects a Subject subclass or kind string, got {model_or_kind!r}")

    sk_info, claim_types = _fetch_kind_and_types(
        cx, kind, coordinate=coord, pending_definitions=pending_definitions
    )

    if sk_info is None:
        if model is None:
            raise PipelineError(
                f"no accepted SubjectKind declares {kind!r}; "
                "author it first or pass a Subject class"
            )
        key_infos = model.key_fields()
        if model.minted:
            raise PipelineError(
                f"SubjectKind {kind!r} is minted (no key ClaimTypes); pipeline targets require keys"
            )
        key_preds = tuple(kf.predicate for kf in key_infos) if key_infos else (f"{kind}.id",)
    else:
        if not sk_info.keys:
            raise PipelineError(
                f"SubjectKind {kind!r} is minted (no key ClaimTypes); pipeline targets require keys"
            )
        key_preds = tuple(sk_info.keys)

    key_map = {} if key is None else dict(key)
    key_specs: list[PipelineKeyPartSpec] = []
    for pred in key_preds:
        leaf = pred.rsplit(".", 1)[-1]
        if pred in claim_types:
            vtype = render_type(claim_types[pred].value)
        elif is_model and leaf in schema_fields:
            vtype = render_type(schema_fields[leaf].field_type)
        elif pred == f"{kind}.id":
            vtype = "string{min_len: 1}"
        else:
            raise PipelineError(f"key ClaimType {pred!r} for kind {kind!r} is not accepted")
        key_specs.append(
            PipelineKeyPartSpec(
                name=leaf,
                predicate=pred,
                value_type=vtype,
                source_field=key_map.get(leaf, leaf),
            )
        )

    key_pred_set = set(key_preds)
    if fields is None:
        if is_model:
            field_pairs = [
                (info.name, info.predicate)
                for info in schema_fields.values()
                if info.predicate not in key_pred_set
            ]
        else:
            field_pairs = [
                (pred.rsplit(".", 1)[-1], pred)
                for pred in sorted(claim_types)
                if pred not in key_pred_set
            ]
    elif isinstance(fields, Mapping):
        field_pairs = [(str(k), str(v)) for k, v in fields.items()]
    else:
        field_pairs = [(str(entry).rsplit(".", 1)[-1], str(entry)) for entry in fields]

    replaces_tuple: tuple[ClaimRoleName, ...] | None = (
        None if replaces is None else tuple(_role_str(item) for item in replaces)
    )
    field_specs: list[PipelineFieldSpec] = []
    for row_field, target_field in field_pairs:
        pred = (
            target_field
            if "." in target_field
            else (
                schema_fields[target_field].predicate
                if target_field in schema_fields
                else f"{kind}.{target_field}"
            )
        )
        ct = claim_types.get(pred)
        if ct is None and "." in target_field:
            # Allow explicit cross-namespace ClaimType registered on this kind.
            try:
                got = cx._client.get(
                    cx._instance_id,
                    request=GetRequest(
                        ref=f"ClaimType:{pred}",
                        detail="proof",
                        at=coord.git_oid,
                        surface="sdk",
                    ),
                )
                proof = got.proof
                if isinstance(proof, Mapping) and isinstance(proof.get("envelope"), Mapping):
                    loaded = ClaimType.model_validate(proof["envelope"])
                    if kind in loaded.allowed_subject_kinds:
                        ct = loaded
            except Exception:
                ct = None

        if ct is not None:
            permitted = tuple(_role_str(r) for r in ct.permitted_roles)
            if role is not None:
                chosen_role = _role_str(role)
                if chosen_role not in permitted:
                    raise PipelineError(
                        f"ClaimType {ct.predicate!r} does not permit role {chosen_role!r}; "
                        f"permitted roles: {', '.join(permitted)}"
                    )
            elif ct.default_role is not None:
                chosen_role = _role_str(ct.default_role)
            elif "observation" in permitted:
                chosen_role = "observation"
            elif len(permitted) == 1:
                chosen_role = permitted[0]
            else:
                raise PipelineError(
                    f"ClaimType {ct.predicate!r} permits multiple roles ({', '.join(permitted)}); "
                    "pass role= explicitly"
                )
            ev_req: EvidenceRequirement = ct.evidence_requirement
            vtype_str = render_type(ct.value)
            cardinality: Literal["one", "many"] = ct.cardinality
        elif is_model and (
            row_field in schema_fields
            or target_field in schema_fields
            or any(info.predicate == pred for info in schema_fields.values())
        ):
            info = next(
                i
                for i in schema_fields.values()
                if i.predicate == pred or i.name in (target_field, row_field)
            )
            chosen_role = _role_str(role or info.spec.role or "normative")
            ev_req = info.spec.evidence or ("captured" if chosen_role == "observation" else "self")
            vtype_str = render_type(info.field_type)
            cardinality = info.cardinality
        else:
            raise PipelineError(f"ClaimType {pred!r} is not declared on SubjectKind {kind!r}")

        field_specs.append(
            PipelineFieldSpec(
                row_field=row_field,
                predicate=pred,
                value_type=vtype_str,
                role=chosen_role,
                evidence_requirement=ev_req,
                cardinality=cardinality,
                replaces=replaces_tuple,
            )
        )

    return build_pipeline_target(
        subject_kind=kind,
        create=create,
        key_specs=key_specs,
        field_specs=field_specs,
        coordinate=coord,
        instance_id=cx._instance_id,
        records_name=records,
    )


class GateFunction(Generic[P, R]):
    """Decorated deterministic gate function with derived pipeline contract metadata."""

    def __init__(
        self,
        fn: Callable[P, R],
        *,
        name: str,
        cx: Cruxible | None = None,
        inputs: Mapping[str, PipelineInput | str]
        | Sequence[PipelineInput]
        | PipelineInput
        | None = None,
        reads: Mapping[str, StatePipelineInput | str] | Sequence[StatePipelineInput] | None = None,
        mandate: GateMandateMode = "settle",
        expires: str | timedelta | datetime | None = "P30D",
        schedule: AuthoringTriggerSchedule | None = None,
        refusals: Mapping[str, str] | Sequence[str | PipelineRefusalSpec] | None = None,
        provider: str | None = None,
        operation: str | None = None,
        bindings: Mapping[str, str] | None = None,
        create: Literal["never", "if_absent"] = "if_absent",
        role: ClaimRole | ClaimRoleName | None = None,
        description: str | None = None,
        line_name: str | None = None,
        mandate_name: str | None = None,
        trigger_name: str | None = None,
        findings: LineFindings | None = None,
    ) -> None:
        self._fn = fn
        self.__name__ = getattr(fn, "__name__", name)
        self.__doc__ = getattr(fn, "__doc__", None)
        self.__wrapped__ = fn
        self.name = name
        self._cx = cx
        self._inputs_arg = inputs
        self._reads_arg = reads
        self.mandate: GateMandateMode = mandate
        self.expires = expires
        self.schedule = schedule
        self.provider = provider
        self.operation = operation
        self.bindings = dict(bindings) if bindings is not None else None
        self.create = create
        self.role = role
        self.description = (
            description or (fn.__doc__ or "").strip() or f"Gate {name}"
        ).splitlines()[0]
        self.line_name = line_name or name
        self.mandate_name = mandate_name or f"{self.line_name}.mandate"
        self.trigger_name = trigger_name or f"{self.line_name}.trigger"
        self.findings = findings

        params, outputs = _inspect_gate_signature(fn, name=name)
        refusal_specs = _normalize_refusals(refusals)
        self._refusal_specs = refusal_specs
        self.spec = GateSpec(
            name=name,
            params=params,
            outputs=outputs,
            mandate=mandate,
            refusal_codes=tuple(item.code for item in refusal_specs),
            description=self.description,
        )

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R:
        return self._fn(*args, **kwargs)

    def _output_record_set_names(self) -> dict[str, str]:
        """Compute deterministic, collision-free record-set names per output kind."""
        mapping: dict[str, str] = {}
        used: set[str] = set()
        for model in self.spec.outputs:
            kind = model.subject_kind()
            rec_name = _default_record_set_name(kind)
            if rec_name in used:
                base = kind.replace(".", "_")
                rec_name = base
                idx = 2
                while rec_name in used:
                    rec_name = f"{base}_{idx}"
                    idx += 1
            used.add(rec_name)
            mapping[kind] = rec_name
        return mapping

    def invoke(
        self, *args: P.args, **kwargs: P.kwargs
    ) -> tuple[dict[str, list[dict[str, Any]]] | None, GateOutcome]:
        """Run locally, serializing returned ``Subject`` objects or mapping ``NeedsReview``."""
        try:
            raw = self._fn(*args, **kwargs)
        except NeedsReview as exc:
            return None, exc.to_gate_outcome()

        if raw is None:
            items: list[Subject] = []
        elif isinstance(raw, Subject):
            items = [raw]
        elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            items = list(raw)
        else:
            raise TypeError(
                f"gate {self.name!r} returned {type(raw).__name__}; "
                "expected Subject or list[Subject]"
            )

        kind_to_rs = self._output_record_set_names()
        grouped: dict[str, list[dict[str, Any]]] = {rs: [] for rs in kind_to_rs.values()}
        allowed_kinds = set(kind_to_rs)
        for item in items:
            if not isinstance(item, Subject):
                raise TypeError(
                    f"gate {self.name!r} emitted non-Subject item of type {type(item).__name__}"
                )
            kind = item.subject_kind()
            if kind not in allowed_kinds:
                raise TypeError(
                    f"gate {self.name!r} emitted undeclared kind {kind!r}; "
                    f"declared: {', '.join(sorted(allowed_kinds))}"
                )
            row: dict[str, Any] = {}
            if item.id:
                row["id"] = item.id
            for fname, info in type(item).subject_fields().items():
                val = getattr(item, fname)
                if val is not None:
                    row[fname] = to_wire_claim_value(info, val)
            rs_name = kind_to_rs[kind]
            grouped.setdefault(rs_name, []).append(row)

        total_rows = sum(len(rows) for rows in grouped.values())
        if total_rows == 0:
            return grouped, GateOutcome(status="no_changes", cause="no_changes")
        return grouped, GateOutcome(status="settled", cause="settled")

    def _resolve_inputs(self, cx: Cruxible) -> tuple[PipelineInput, ...]:
        resolved: list[PipelineInput] = []
        explicit_inputs: dict[str, PipelineInput | str] = {}
        if isinstance(
            self._inputs_arg, (FilePipelineInput, SourcePipelineInput, StatePipelineInput)
        ):
            explicit_inputs[self._inputs_arg.name] = self._inputs_arg
        elif isinstance(self._inputs_arg, Mapping):
            explicit_inputs.update({str(k): v for k, v in self._inputs_arg.items()})
        elif isinstance(self._inputs_arg, Sequence) and not isinstance(self._inputs_arg, str):
            for entry in self._inputs_arg:
                explicit_inputs[entry.name] = entry

        explicit_reads: dict[str, StatePipelineInput | str] = {}
        if isinstance(self._reads_arg, Mapping):
            explicit_reads.update({str(k): v for k, v in self._reads_arg.items()})
        elif isinstance(self._reads_arg, Sequence) and not isinstance(self._reads_arg, str):
            for entry in self._reads_arg:
                explicit_reads[entry.name] = entry

        used_input_keys: set[str] = set()
        used_read_keys: set[str] = set()
        for param in self.spec.params:
            if param.name in explicit_inputs:
                val = explicit_inputs[param.name]
                used_input_keys.add(param.name)
                if isinstance(val, str):
                    resolved.append(cx.source_input(param.name, capture_contract=val))
                else:
                    resolved.append(val)
            elif param.name in explicit_reads:
                val = explicit_reads[param.name]
                used_read_keys.add(param.name)
                if isinstance(val, str):
                    resolved.append(cx.state_input(param.name, query=val))
                else:
                    resolved.append(val)
            elif param.kind == "state" and param.subject_model is not None:
                model = param.subject_model
                fields = model.subject_fields()
                if not fields:
                    raise PipelineError(
                        f"gate {self.name!r}: state parameter {param.name!r} ({model.__name__}) "
                        "has no fields; pass reads={...} explicitly"
                    )
                first_pred = next(iter(fields.values())).predicate
                resolved.append(
                    cx.state_input(
                        param.name,
                        claim_type=first_pred,
                        subject_kind=model.subject_kind(),
                        all=1000,
                    )
                )
            else:
                raise PipelineError(
                    f"gate {self.name!r}: input parameter {param.name!r} needs an entry in "
                    "inputs= (for example cx.file_input(...) or cx.source_input(...))"
                )

        for key, val in explicit_inputs.items():
            if key not in used_input_keys:
                resolved.append(
                    cx.source_input(key, capture_contract=val) if isinstance(val, str) else val
                )
        for key, val in explicit_reads.items():
            if key not in used_read_keys:
                resolved.append(cx.state_input(key, query=val) if isinstance(val, str) else val)
        return tuple(resolved)

    def pipeline(
        self,
        cx: Cruxible | None = None,
        *,
        pending_definitions: Sequence[WriteDefinitionInput] = (),
        rationale: str | None = None,
    ) -> PipelineDraft:
        """Build the underlying rev-77 ``PipelineDraft`` for this gate."""
        client_cx = cx or self._cx
        if client_cx is None:
            raise PipelineError(f"gate {self.name!r} is not bound to a Cruxible connection")
        targets = tuple(
            build_subject_pipeline_target(
                client_cx,
                model,
                create=self.create,
                role=self.role,
                pending_definitions=pending_definitions,
            )
            for model in self.spec.outputs
        )
        outputs_arg: PipelineTarget | dict[str, PipelineTarget]
        if len(targets) == 1:
            outputs_arg = targets[0]
        else:
            kind_to_rs = self._output_record_set_names()
            output_map: dict[str, PipelineTarget] = {}
            for target in targets:
                rec_name = target.records_name or kind_to_rs[target.subject_kind]
                output_map[rec_name] = target
            outputs_arg = output_map
        inputs = self._resolve_inputs(client_cx)
        return client_cx.pipeline(
            self.name,
            inputs=inputs,
            outputs=outputs_arg,
            refusals=self._refusal_specs,
            description=self.description,
            rationale=rationale or f"Author gate {self.name}.",
        )


def _normalize_refusals(
    refusals: Mapping[str, str] | Sequence[str | PipelineRefusalSpec] | None,
) -> tuple[PipelineRefusalSpec, ...]:
    specs: dict[str, PipelineRefusalSpec] = {
        "needs_review": PipelineRefusalSpec(
            code="needs_review",
            description="Gate raised NeedsReview requiring human review.",
        )
    }
    if isinstance(refusals, Mapping):
        for code, desc in refusals.items():
            specs[str(code)] = PipelineRefusalSpec(code=str(code), description=str(desc))
    elif refusals is not None:
        for item in refusals:
            if isinstance(item, PipelineRefusalSpec):
                specs[item.code] = item
            else:
                specs[str(item)] = PipelineRefusalSpec(code=str(item))
    return tuple(specs[k] for k in sorted(specs))


def gate(
    name: str,
    *,
    cx: Cruxible | None = None,
    inputs: Mapping[str, PipelineInput | str]
    | Sequence[PipelineInput]
    | PipelineInput
    | None = None,
    reads: Mapping[str, StatePipelineInput | str] | Sequence[StatePipelineInput] | None = None,
    mandate: GateMandateMode = "settle",
    expires: str | timedelta | datetime | None = "P30D",
    schedule: AuthoringTriggerSchedule | None = None,
    refusals: Mapping[str, str] | Sequence[str | PipelineRefusalSpec] | None = None,
    provider: str | None = None,
    operation: str | None = None,
    bindings: Mapping[str, str] | None = None,
    create: Literal["never", "if_absent"] = "if_absent",
    role: ClaimRole | ClaimRoleName | None = None,
    description: str | None = None,
    line_name: str | None = None,
    mandate_name: str | None = None,
    trigger_name: str | None = None,
    findings: LineFindings | None = None,
) -> Callable[[Callable[P, R]], GateFunction[P, R]]:
    """Decorate a plain typed Python function as a Cruxible deterministic gate."""

    def decorator(fn: Callable[P, R]) -> GateFunction[P, R]:
        return GateFunction(
            fn,
            name=name,
            cx=cx,
            inputs=inputs,
            reads=reads,
            mandate=mandate,
            expires=expires,
            schedule=schedule,
            refusals=refusals,
            provider=provider,
            operation=operation,
            bindings=bindings,
            create=create,
            role=role,
            description=description,
            line_name=line_name,
            mandate_name=mandate_name,
            trigger_name=trigger_name,
            findings=findings,
        )

    return decorator


def _synth_to_inputs(pipe: PipelineDraft) -> list[WriteDefinitionInput]:
    synth = pipe._synthesize()
    out: list[WriteDefinitionInput] = []
    for c_name, c_ver, c_fields, c_desc in synth.contracts_to_author:
        field_inputs = {
            fname: (
                fspec
                if isinstance(fspec, ContractFieldInput)
                else ContractFieldInput(type=str(fspec))
            )
            for fname, fspec in c_fields.items()
        }
        out.append(
            ContractInput(
                kind="contract",
                name=c_name,
                version=c_ver,
                description=c_desc,
                fields=cast(dict[str, str | ContractFieldInput], field_inputs),
            )
        )
    if synth.capture_contract_to_author is not None:
        out.append(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=synth.capture_contract_to_author,
            )
        )
    if synth.capability_to_author is not None:
        cap_name, cap_ver, cap_desc, in_ref, out_ref = synth.capability_to_author
        out.append(
            CapabilityInput.model_validate(
                {
                    "kind": "capability",
                    "name": cap_name,
                    "version": cap_ver,
                    "description": cap_desc,
                    "effect": "pure",
                    "in": in_ref,
                    "out": out_ref,
                }
            )
        )
    for successor_ct in synth.claim_type_successions:
        out.append(
            ClaimTypeSuccessionInput(
                kind="claim_type_succession",
                successor=successor_ct,
                carry_all=True,
            )
        )
    out.append(ProcedureInput(kind="procedure", spec=synth.procedure_sequence.spec()))
    return out


def _procedure_exists(cx: Cruxible, name: str, *, coordinate: AcceptedCoordinate) -> bool:
    from cruxible_client._error_base import CoreError

    try:
        got = cx._get(f"Procedure:{name}", "proof", None, coordinate)  # noqa: SLF001
    except CoreError:
        return False
    return isinstance(got.proof, Mapping) and (
        isinstance(got.proof.get("envelope"), Mapping) or bool(got.proof.get("artifact_digest"))
    )


def _merge_reduce_bindings(
    *,
    base_bindings: Mapping[str, str] | None,
    override_bindings: Mapping[str, str] | None,
    provider: str | None,
    operation: str | None,
) -> dict[str, str]:
    merged: dict[str, str] = {}
    if base_bindings:
        merged.update({str(k): str(v) for k, v in base_bindings.items()})
    if override_bindings:
        merged.update({str(k): str(v) for k, v in override_bindings.items()})
    if provider is not None and "reduce" not in merged:
        merged["reduce"] = f"{provider}#{operation}" if operation else provider
    return merged


def compile_gate_definitions(
    cx: Cruxible,
    fn: GateFunction[Any, Any] | PipelineDraft,
    *,
    bindings: Mapping[str, str] | None = None,
    provider: str | None = None,
    operation: str | None = None,
    mandate: GateMandateMode | None = None,
    expires: str | timedelta | datetime | None = None,
    schedule: AuthoringTriggerSchedule | None = None,
    carry_lines: bool = True,
    renew_mandate: bool = True,
    line_name: str | None = None,
    mandate_name: str | None = None,
    trigger_name: str | None = None,
    findings: LineFindings | None = None,
    pending_definitions: Sequence[WriteDefinitionInput] = (),
) -> tuple[str, tuple[WriteDefinitionInput, ...]]:
    """Compile a new gate registration or atomic single-tx gate succession (T-S4)."""
    if isinstance(fn, GateFunction):
        pipe = fn.pipeline(cx, pending_definitions=pending_definitions)
        eff_mandate: GateMandateMode = fn.mandate if mandate is None else mandate
        eff_expires = fn.expires if expires is None else expires
        eff_schedule = fn.schedule if schedule is None else schedule
        eff_line_name = line_name or fn.line_name
        eff_mandate_name = mandate_name or fn.mandate_name
        eff_trigger_name = trigger_name or fn.trigger_name
        eff_findings = findings or fn.findings
        eff_bindings = _merge_reduce_bindings(
            base_bindings=fn.bindings,
            override_bindings=bindings,
            provider=provider or fn.provider,
            operation=operation or fn.operation,
        )
    elif isinstance(fn, PipelineDraft):
        pipe = fn
        eff_mandate = "settle" if mandate is None else mandate
        eff_expires = "P30D" if expires is None else expires
        eff_schedule = schedule
        eff_line_name = line_name or pipe.name
        eff_mandate_name = mandate_name or f"{eff_line_name}.mandate"
        eff_trigger_name = trigger_name or f"{eff_line_name}.trigger"
        eff_findings = findings
        eff_bindings = _merge_reduce_bindings(
            base_bindings=None,
            override_bindings=bindings,
            provider=provider,
            operation=operation,
        )
    else:
        raise TypeError(
            "tx.gate() expects a @cx.gate-decorated function or PipelineDraft, "
            f"got {type(fn).__name__}"
        )

    members: list[WriteDefinitionInput] = _synth_to_inputs(pipe)
    exists = _procedure_exists(cx, pipe.name, coordinate=pipe.coordinate)

    if exists:
        # T-S4: fold Procedure succession + Line carry + Mandate renewal into ONE tx.
        from cruxible_client.authoring.automation import (
            _line_acquisition_for_carry,
            _line_bindings_for_carry,
            _line_budgets_for_carry,
            _line_secrets_for_carry,
            _propose_namespace_for_demoted,
        )

        succ = pipe.succeed(
            carry_lines=carry_lines,
            bindings=eff_bindings or None,
            renew_mandate=renew_mandate and eff_mandate == "settle",
            mandate_expires=eff_expires,
        )
        closure = succ._compute_closure()
        if carry_lines:
            for line_summary in closure.affected_lines:
                spec = closure.line_specs[line_summary.name]
                carried_bindings = _line_bindings_for_carry(
                    spec,
                    old_slot_caps=closure.old_slot_caps,
                    new_slot_caps=closure.new_slot_caps,
                    override_bindings=eff_bindings or None,
                )
                carried_secrets = _line_secrets_for_carry(
                    spec,
                    old_slot_caps=closure.old_slot_caps,
                    new_slot_caps=closure.new_slot_caps,
                )
                carried_acq = _line_acquisition_for_carry(spec)
                carried_budgets = _line_budgets_for_carry(spec)
                members.append(
                    LineInput(
                        kind="line",
                        name=line_summary.name,
                        procedure_name=pipe.name,
                        bindings=carried_bindings,
                        secrets=cast(Any, carried_secrets),
                        findings=eff_findings or spec.findings,
                        acquisition=cast(Any, carried_acq),
                        max_authority=spec.max_authority,
                        trigger_input=spec.trigger_input,
                        parameters=dict(cast(Mapping[str, Any], spec.parameters)),
                        budgets=cast(Any, carried_budgets),
                        occurrence_epoch=int(spec.occurrence_epoch),
                    )
                )
            for m_summary in closure.affected_mandates:
                m_spec = closure.mandate_specs[m_summary.name]
                if (
                    renew_mandate
                    and eff_mandate == "settle"
                    and m_spec.grants == "settle"
                    and m_spec.scope
                ):
                    members.append(
                        succ._renewed_settle_mandate_input(m_summary.name, m_summary.line, m_spec)
                    )
                else:
                    members.append(
                        ProcedureMandateInput(
                            kind="procedure_mandate",
                            name=m_summary.name,
                            line_name=m_summary.line,
                            grants="propose",
                            namespace=_propose_namespace_for_demoted(m_spec),
                            valid_from=m_spec.valid_from,
                            expires_at=m_spec.expires_at,
                            suspended=m_spec.suspended,
                        )
                    )
        return pipe.name, tuple(members)

    # New gate registration: optionally bind Line + Mandate + Trigger in the same atomic proposal.
    if eff_bindings or eff_schedule is not None or line_name is not None:
        max_auth: Literal["observe", "propose", "settle"] = (
            "settle" if eff_mandate == "settle" else "propose"
        )
        members.append(
            LineInput(
                kind="line",
                name=eff_line_name,
                procedure_name=pipe.name,
                bindings=eff_bindings,
                findings=eff_findings or LineFindings(),
                max_authority=max_auth,
            )
        )
        if eff_mandate != "none":
            expires_str, expires_dt = _format_expires(eff_expires)
            create_kinds = tuple(
                sorted(
                    {
                        target.subject_kind
                        for _rs, target in pipe.outputs
                        if target.create == "if_absent"
                    }
                )
            )
            if eff_mandate == "propose":
                namespaces = ["claims", *(f"subjects/{k}" for k in create_kinds)]
                members.append(
                    ProcedureMandateInput(
                        kind="procedure_mandate",
                        name=eff_mandate_name,
                        line_name=eff_line_name,
                        grants="propose",
                        namespace=tuple(dict.fromkeys(namespaces)),
                        expires=expires_str,
                        expires_at=expires_dt,
                    )
                )
            else:
                predicates = sorted(
                    {f.predicate for _rs, target in pipe.outputs for f in target.fields}
                )
                scope_items = tuple(
                    MandateScopeAuthoring.model_validate(
                        {
                            "claim_type": pred,
                            "changes": {
                                "create": {"basis": ["extracted", "derived"]},
                                "revise": {"basis": ["extracted", "derived"]},
                            },
                        }
                    )
                    for pred in predicates
                )
                members.append(
                    ProcedureMandateInput(
                        kind="procedure_mandate",
                        name=eff_mandate_name,
                        line_name=eff_line_name,
                        grants="settle",
                        namespace=("claims",),
                        expires=expires_str,
                        expires_at=expires_dt,
                        scope=scope_items,
                        subject_creation=create_kinds,
                    )
                )
        if eff_schedule is not None:
            members.append(
                TriggerInput(
                    kind="trigger",
                    name=eff_trigger_name,
                    schedule=eff_schedule,
                    line_name=eff_line_name,
                )
            )

    return pipe.name, tuple(members)


__all__ = [
    "GateFunction",
    "GateMandateMode",
    "GateParamContract",
    "GateSpec",
    "NeedsReview",
    "build_subject_pipeline_target",
    "compile_gate_definitions",
    "gate",
]
