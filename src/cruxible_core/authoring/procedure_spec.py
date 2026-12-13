"""Coordinate-bound vocabulary for authored Procedures; no reference pinning here."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from cruxible_client.contracts.capabilities import (
    Capability,
    capability_pin,
    tree_capability_resolver,
)
from cruxible_client.contracts.procedures.authored import (
    CallStep,
    ProcedureSpec,
    ProcedureSpecError,
    lower_procedure_spec,
    refuse_closed_steps,
)
from cruxible_client.contracts.procedures.slots import ProcedureSlot
from cruxible_client.contracts.shapes import Contract, ContractRef, contract_digest
from cruxible_client.contracts.workspace_file import (
    workspace_read_operation,
    workspace_read_problem,
    workspace_static_path_problem,
)
from cruxible_core.capabilities.artifact import BUILTIN_CAPABILITY_NAMES
from cruxible_core.indexes.evaluated_state import EvaluationRows


def resolve_procedure_spec(
    instance: Any,
    base: Any,
    tree: Mapping[str, bytes],
    spec: ProcedureSpec,
    candidate_paths: tuple[str, ...],
) -> Any:
    """Resolve only named artifacts and the slot capabilities a Procedure pins.

    A Procedure names no provider: a slot names one capability version, pinned
    here to its exact digest in ``tree`` (the base plus this change set), and a
    call step is typed against that capability's request and result Contracts;
    a Line binds the slot. A call on a capability core's builtin serves
    (``workspace.file``, ``workspace.files``) is typed the same way; its request
    may declare only fields the builtin reads, and its Capture lands only under
    a kind core can derive the read's source from. A step outside the Procedure
    template is refused first, for every Procedure (D-R37 h1).
    """
    refuse_closed_steps(spec)
    with instance.bind_accepted_projection(base) as projection:
        rows = EvaluationRows(projection)
        edits = {path: tree[path] for path in candidate_paths if path in tree}
        selected = rows.overlay(edits) if edits else rows
        cache: dict[str, Any] = {}
        step_paths = {id(step): f"$.steps[{index}]" for index, step in enumerate(spec.steps)}

        def maybe_source(identity: str) -> Any:
            if identity not in cache:
                cache[identity] = selected.source(identity)
            return cache[identity]

        def source(identity: str, path: str) -> Any:
            value = maybe_source(identity)
            if (
                value is None
                or getattr(getattr(value, "lifecycle", None), "state", "live") != "live"
            ):
                from cruxible_client.contracts.errors import ReadRefusalError
                from cruxible_core.service.discovery.get import resolve_get_ref

                # Keep the indexed exact-name clean path. On refusal, reuse
                # discovery's existing nearest-name diagnostics for this kind.
                candidates: tuple[str, ...]
                try:
                    found = resolve_get_ref(instance, base, identity)
                    candidates = (found.display,) if found.identity != identity else ()
                except ReadRefusalError as exc:
                    candidates = exc.candidates
                raise ProcedureSpecError(
                    "artifact_reference_unresolved",
                    path,
                    f"{identity} is not live at the candidate tree. "
                    f"Nearest candidates: {list(candidates)}",
                )
            return value

        def contract(ref: ContractRef, path: str) -> Contract:
            from cruxible_client.contracts.shapes import contract_identity

            value = source(contract_identity(ref.name, ref.version).qualified, path)
            if not isinstance(value, Contract):
                raise ProcedureSpecError(
                    "artifact_reference_unresolved", path, f"{ref.spelling} is not a Contract"
                )
            return value

        capability_at = tree_capability_resolver(tree)

        def slot_capability(name: str, slot: ProcedureSlot) -> Capability:
            """The capability ``slot`` names, at the base or in this change set."""

            path = f"$.slots.{name}.capability"
            ref = slot.capability
            found = capability_at(ref.model_copy(update={"digest": None}))
            if found is None:
                raise ProcedureSpecError(
                    "slot_capability_unresolved",
                    path,
                    f"Slot {name!r} names capability {ref.spelling}, which is not accepted "
                    "at the base or authored in this change set.",
                    repair=f"Author capability {ref.spelling} first (or in the same change "
                    "set), or name an accepted capability version.",
                )
            digest = capability_pin(found).digest
            if ref.digest is not None and ref.digest != digest:
                raise ProcedureSpecError(
                    "slot_capability_digest_mismatch",
                    path,
                    f"Slot {name!r} pins capability {ref.spelling} at {ref.digest}; the "
                    f"accepted version is {digest}.",
                    repair="Name the capability as name@N without a digest; authoring pins it.",
                )
            return found

        def pinned(name: str, slot: ProcedureSlot) -> ProcedureSlot:
            return slot.model_copy(
                update={"capability": capability_pin(slot_capability(name, slot))}
            )

        def slot_name_of(slot: ProcedureSlot) -> str:
            return next(key for key, value in spec.slots.items() if value is slot)

        def resolve_ref(ref: ContractRef) -> Contract | None:
            from cruxible_client.contracts.shapes import contract_identity

            value = maybe_source(contract_identity(ref.name, ref.version).qualified)
            return value if isinstance(value, Contract) else None

        def extract_layout(step: Any) -> dict[str, Any]:
            """An extract step through its call's CaptureKind layout: the row typing its
            records, or the layout refusal at the step's path."""

            from cruxible_client.contracts.procedures.layout_extract import (
                LayoutExtractNode,
                LayoutExtractRefused,
                resolve_layout_extract,
            )
            from cruxible_client.contracts.provider_operations import capture_list_fields

            path = step_paths.get(id(step), "$.steps")
            alias, field = step.capture.step, step.capture.path[0]
            call = next(
                (item for item in spec.steps if isinstance(item, CallStep) and item.call == alias),
                None,
            )
            kind_name = None if call is None else call.captures.get(field)
            reads_list = False
            if call is not None and kind_name is not None:
                slot = spec.slots.get(call.slot)
                if slot is not None:
                    out = contract(slot_capability(call.slot, slot).out, path)
                    reads_list = field in {name for name, _kind, _cap in capture_list_fields(out)}
            elif field == "capture":
                from cruxible_client.contracts.procedures.authored import ReadStep

                source_read = next(
                    (
                        item
                        for item in spec.steps
                        if isinstance(item, ReadStep)
                        and item.read == alias
                        and item.source_id is not None
                    ),
                    None,
                )
                kind_name = None if source_read is None else source_read.capture_contract
            if kind_name is None:
                # The graph law names a capture no acquiring call or source read commits.
                return {}
            kind = source(
                "CaptureContract:" + kind_name.removeprefix("CaptureContract:"), path + ".capture"
            )
            decoding = getattr(kind, "decoding", None)
            if decoding is not None and decoding.format != "json":
                raise ProcedureSpecError(
                    "extract_format_unsupported",
                    path + ".capture",
                    f"core extracts json only, not {decoding.format}",
                    repair="Parse CSV through a provider operation and emit JSON, or use a json "
                    "CaptureContract.",
                )
            node = LayoutExtractNode.model_validate(
                {
                    "node_id": step.id or step.extract,
                    "capture": f"$steps.{alias}.{field}",
                    "records": step.records,
                    "header": step.header,
                    "key": {part: rule.model_dump() for part, rule in step.key.items()},
                    "duplicates": step.duplicates,
                    "only_keys": None if step.only_keys is None else [],
                    "as": step.extract,
                }
            )
            try:
                resolved = resolve_layout_extract(
                    node, getattr(kind, "layout", None), reads_list=reads_list
                )
            except LayoutExtractRefused as refused:
                raise ProcedureSpecError(
                    refused.code.rsplit(".", 1)[-1],
                    path,
                    refused.message,
                    repair=f"Name a record set and header fields CaptureKind {kind_name} "
                    "declares in its layout, or add them to the kind's layout.",
                ) from refused
            row = resolved.row
            if row.digest is None:
                row = row.model_copy(update={"digest": contract_digest(contract(row, path)).tagged})
            return {"row": row.model_dump(mode="json")}

        def resolve(kind: str, name: Any) -> Any:
            if kind == "source":
                authored_path = step_paths[id(name)]
                resolved_source = source(
                    "Source:" + name.source_id.removeprefix("Source:"),
                    authored_path + ".source_id",
                )
                resolved_cc = source(
                    "CaptureContract:" + name.capture_contract.removeprefix("CaptureContract:"),
                    authored_path + ".capture_contract",
                )
                if (
                    name.source_class is not None
                    and getattr(resolved_source, "source_class", None) != name.source_class
                ):
                    raise ProcedureSpecError(
                        "procedure_step_invalid",
                        authored_path + ".source_class",
                        f"Source:{name.source_id} has source_class "
                        f"{getattr(resolved_source, 'source_class', None)!r}, not "
                        f"{name.source_class!r}",
                    )
                return {"capture_contract": resolved_cc.identity.name}
            if kind == "query":
                return source(
                    "QueryDefinition:" + name.query.removeprefix("QueryDefinition:"),
                    step_paths[id(name)] + ".query",
                )
            if kind == "contract":
                return resolve_ref(name)
            if kind == "procedure_output":
                from cruxible_client.contracts.shapes import contract_ref_for_identity

                child = source(
                    "Procedure:" + name.invoke.removeprefix("Procedure:"),
                    step_paths[id(name)] + ".invoke",
                )
                output = resolve_ref(
                    contract_ref_for_identity(child.definition.contract_out.target)
                )
                return output
            if kind == "claim":
                from cruxible_client.contracts.procedures.views import claim_view_contract

                claim_type = source(
                    "ClaimType:" + name.claim_type.removeprefix("ClaimType:"),
                    step_paths[id(name)] + ".claim_type",
                )
                shape = claim_type.structure
                subject_kind = name.subject_kind or (
                    shape.allowed_subject_kinds[0]
                    if len(shape.allowed_subject_kinds) == 1
                    else None
                )
                if subject_kind not in shape.allowed_subject_kinds:
                    raise ProcedureSpecError(
                        "procedure_operand_type_mismatch",
                        step_paths.get(id(name), "$.steps"),
                        "Declare one of the ClaimType subject kinds: "
                        + str(shape.allowed_subject_kinds),
                    )
                return {"output": claim_view_contract(shape).fields, "subject_kind": subject_kind}
            if kind == "slot":
                assert isinstance(name, ProcedureSlot)
                return pinned(slot_name_of(name), name)
            if kind == "extract_layout":
                return extract_layout(name)
            step = name
            authored_path = step_paths.get(id(step), "$.steps")
            acquiring = isinstance(step, CallStep) and bool(step.captures)
            captures = (
                [
                    source(
                        "CaptureContract:" + name.removeprefix("CaptureContract:"),
                        f"{authored_path}.captures.{field}",
                    )
                    for field, name in sorted(step.captures.items())
                ]
                if acquiring
                else []
            )
            capture = captures[0] if len(captures) == 1 else None
            slot = spec.slots[step.slot]
            capability = slot_capability(step.slot, slot)
            input_view = contract(capability.in_, authored_path)
            output_view = contract(capability.out, authored_path)
            output_fields: Any = output_view.fields
            builtin = (
                workspace_read_operation(slot.capability.name)
                if slot.capability.name in BUILTIN_CAPABILITY_NAMES
                else None
            )
            if builtin is not None:
                _check_workspace_read(
                    builtin,
                    capability,
                    input_view,
                    output_view,
                    capture,
                    path=authored_path,
                    captures=step.captures,
                    step_input=step.input,
                )
            if acquiring:
                from cruxible_client.contracts.shapes import (
                    ANY_CAPTURE_KIND,
                    CaptureType,
                    ListType,
                )

                # A capture<*> field, or a list<capture<*>>'s members, is typed by
                # the kind the call's captures map binds (D-R37 a1). A Capture is
                # always a named field of the out Contract; the capture law
                # refuses captures that name a field it does not declare.
                bound = {
                    field: resolved.identity.name
                    for field, resolved in zip(sorted(step.captures), captures, strict=True)
                }
                retyped = dict(output_fields)
                for field, declared in output_fields.items():
                    bound_kind = bound.get(field)
                    typed = declared.type
                    if bound_kind is None:
                        continue
                    if isinstance(typed, CaptureType) and typed.capture_kind == ANY_CAPTURE_KIND:
                        retyped[field] = declared.model_copy(
                            update={"type": CaptureType(capture_kind=bound_kind)}
                        )
                    elif (
                        isinstance(typed, ListType)
                        and isinstance(typed.item, CaptureType)
                        and typed.item.capture_kind == ANY_CAPTURE_KIND
                    ):
                        retyped[field] = declared.model_copy(
                            update={
                                "type": typed.model_copy(
                                    update={"item": CaptureType(capture_kind=bound_kind)}
                                )
                            }
                        )
                output_fields = retyped
            return {
                "input": input_view.fields,
                # A builtin read's request is typed like any call's; a provider's
                # acquiring call is not typed here yet.
                "acquiring_input": input_view.fields if builtin is not None else None,
                "input_allow_extra": False,
                "output": output_fields,
                "output_contract": dict(output_fields),
            }

        def maybe_source_identity(identity: Any) -> Any:
            # Inline boundaries are co-proposed after this check. Type their
            # declared fields now, rather than reading the previous version.
            from cruxible_client.contracts.procedures.authored import generated_contract_name

            if identity.kind == "Contract":
                for role, fields in lowered.generated.items():
                    name = generated_contract_name(spec.procedure, role)
                    if identity.name == name + "/v1":
                        return Contract(name=name, version=1, fields=fields)
            return maybe_source(identity.qualified)

        lowered = lower_procedure_spec(spec, resolve=resolve)
        from cruxible_client.contracts.procedures.graph import ProcedureGraphFormatError
        from cruxible_client.contracts.procedures.models import ProcedureDefinition
        from cruxible_core.procedures.claims_typing import (
            ClaimsTypingRefused,
            validate_claims_templates,
        )

        # Definition/graph errors retain the ordinary authoring refusal; only
        # Claims vocabulary errors belong to claims_type_invalid.
        try:
            definition = ProcedureDefinition.model_validate(lowered.definition)
        except (ValueError, ProcedureGraphFormatError):
            # The ordinary definition lowerer validates again after boundary
            # Contracts are co-proposed and supplies the typed refusal/repair.
            return lowered
        from cruxible_core.procedures.query_rows import (
            ItemReferenceUnresolved,
            validate_row_references,
        )

        try:
            validate_row_references(definition, maybe_source_identity)
        except ItemReferenceUnresolved as exc:
            raise ProcedureSpecError(
                "item_reference_unresolved",
                _claims_refusal_path(spec, exc),
                f"Procedure {spec.procedure}: {exc}",
                repair=exc.repair,
            ) from exc
        _check_claims_implicit_key_duplicates(spec, definition, maybe_source=maybe_source)
        try:
            validate_claims_templates(definition, maybe_source_identity)
        except (ClaimsTypingRefused, ValueError) as exc:
            raise ProcedureSpecError(
                getattr(exc, "code", "claims_type_invalid").rsplit(".", 1)[-1],
                _claims_refusal_path(spec, exc),
                f"Procedure {spec.procedure}: {exc}",
            ) from exc
        _check_authored_claims_and_derive_preflight(
            spec,
            definition,
            capability_at=capability_at,
            resolve_contract=resolve_ref,
            maybe_source=maybe_source,
        )
        return lowered


def _check_claims_implicit_key_duplicates(
    spec: ProcedureSpec,
    definition: Any,
    *,
    maybe_source: Any,
) -> None:
    """Refuse explicit key ClaimType writes when subject.create implicitly writes keys."""

    from cruxible_client.contracts.procedures.authored import authored_step_path
    from cruxible_client.contracts.procedures.claims import ClaimsNode

    for node in definition.nodes:
        if not isinstance(node, ClaimsNode):
            continue
        for group in node.target_groups():
            if group.subject.create == "never":
                continue
            kind = maybe_source("SubjectKind:" + group.subject.kind.removeprefix("SubjectKind:"))
            if kind is None:
                continue
            key_predicates = set(getattr(kind, "keys", ()))
            elem_prefix = f"groups.{group.name}." if node.is_grouped else ""
            for position, mapping in enumerate(group.claims):
                pred = mapping.claim_type.target.name
                if pred in key_predicates:
                    step_path = authored_step_path(spec, node.node_id)
                    raise ProcedureSpecError(
                        "claims_implicit_key_duplicate",
                        f"{step_path}.{elem_prefix}claims[{position}].claim_type",
                        f"Procedure {spec.procedure}: {elem_prefix}claims[{position}] explicitly "
                        f"writes key ClaimType {pred!r} while subject.create is "
                        f"{group.subject.create!r}; Subject creation already writes every "
                        "SubjectKind key ClaimType from subject.key.",
                        repair=(
                            f"Remove {pred!r} from {elem_prefix}claims[{position}] (subject.key "
                            "already writes it on Subject creation), or set subject.create='never'."
                        ),
                    )


def _check_authored_claims_and_derive_preflight(
    spec: ProcedureSpec,
    definition: Any,
    *,
    capability_at: Any,
    resolve_contract: Any,
    maybe_source: Any,
) -> None:
    """Unified single-pass authoring preflight checks on lowered Procedure definitions."""

    from cruxible_client.contracts.procedures.authored import authored_step_path
    from cruxible_client.contracts.procedures.line_specs import (
        claims_evidence_admission_problems,
        procedure_derive_output_grade_problem,
    )

    def _capture_contract(name: str) -> Any:
        return maybe_source("CaptureContract:" + name.removeprefix("CaptureContract:"))

    def _claim_type(name: str) -> Any:
        return maybe_source("ClaimType:" + name.removeprefix("ClaimType:"))

    grade_problem = procedure_derive_output_grade_problem(
        definition,
        capabilities=lambda ref: capability_at(ref.model_copy(update={"digest": None})),
        contracts=resolve_contract,
        capture_contracts=_capture_contract,
    )
    if grade_problem is not None:
        code, node_id, message, repair = grade_problem
        raise ProcedureSpecError(
            code.rsplit(".", 1)[-1],
            authored_step_path(spec, node_id),
            message,
            repair=repair,
        )

    admission_problems = claims_evidence_admission_problems(
        definition,
        claim_types=_claim_type,
        capture_contracts=_capture_contract,
        contracts=resolve_contract,
    )
    if admission_problems:
        code, node_id, element, message = admission_problems[0]
        step_path = authored_step_path(spec, node_id)
        raise ProcedureSpecError(
            code.rsplit(".", 1)[-1],
            f"{step_path}.{element}",
            message,
            repair=(
                "Add the produced CaptureContract to the target ClaimType's evidence "
                "admission rules, or extract from an admitted CaptureContract."
            ),
        )


def _check_workspace_read(
    builtin: str,
    capability: Capability,
    request: Contract,
    result: Contract,
    capture: Any,
    *,
    path: str,
    captures: Mapping[str, str],
    step_input: object = None,
) -> None:
    """Refuse a call core's builtin could not serve as authored (section 7.4).

    The same check the Procedure acceptance law makes
    (:func:`workspace_read_problem`), plus static refusal of protected workspace
    paths (``.cruxible/``, ``.git/``, client custody files) when input is literal.
    """

    problem = workspace_read_problem(
        builtin,  # type: ignore[arg-type]
        capability=capability.ref.spelling,
        request=request,
        result=result,
        capture_kind=capture,
        capture_field=next(iter(captures), None) if len(captures) == 1 else None,
    )
    if problem is None:
        problem = workspace_static_path_problem(
            builtin,  # type: ignore[arg-type]
            step_input,
        )
    if problem is None:
        return
    repairs = {
        "workspace_request_field_unread": "Remove the field from the request Contract in a new "
        f"version of {capability.name}, or pin a version whose request declares only fields "
        "the builtin reads.",
        "workspace_result_field_unserved": "Declare exactly the result field the builtin "
        f"returns in a new version of {capability.name}, or pin a version that does.",
        "workspace_read_kind_unsupported": "Land the read under a CaptureKind with one "
        "coordinate and one selector schema (an http_response kind).",
        "workspace_protected_path": "Read a regular file outside protected paths (.cruxible/, "
        ".git/, client custody files) or read governed state via a Query/Claim read step.",
    }
    raise ProcedureSpecError(
        problem.code, f"{path}.{problem.element}", problem.message, repair=repairs[problem.code]
    )


def _claims_refusal_path(spec: Any, refusal: Exception) -> str:
    """The authored element a Claims typing refusal names: its step, then its template."""

    from cruxible_client.contracts.procedures.authored import authored_step_path

    step = authored_step_path(spec, getattr(refusal, "node_id", None))
    element = getattr(refusal, "element", None)
    return step if element is None or step == "$.steps" else f"{step}.{element}"
