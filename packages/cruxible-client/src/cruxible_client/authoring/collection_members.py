"""Targeted single-member collection edits for ``Tx`` (``add_member`` / ``remove_member``).

These helpers lower single-member additions and removals directly to ``AddChange``
and ``RetireChange(target=SlotRef(..., value=...))`` without fetching unrelated
collection members into the client. Unrelated members and their evidence stay
untouched, and absent-target removals refuse strictly on the daemon.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, TypeVar, cast

from cruxible_client.authoring.cite import CiteInput
from cruxible_client.authoring.schema import (
    Ref,
    Subject,
    SubjectFieldInfo,
    _coerce_single_value,
    to_wire_claim_value,
)
from cruxible_client.contracts.shapes import ListType
from cruxible_client.contracts.write import (
    AddChange,
    CreatedSubject,
    RetireChange,
    SlotRef,
    SubjectTarget,
    WriteRetireReason,
    WriteRole,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cruxible_client.authoring.tx import Tx

S = TypeVar("S", bound=Subject)
_UNSET_MEMBER_ARG: Any = object()


def _resolve_member_call(
    verb: str,
    model_or_ref: type[S] | Ref[S],
    subject_id_or_field: Any,
    field_or_value: Any,
    value: Any,
) -> tuple[type[S], str | Ref[S], str, Any]:
    """Unpack either ``(typed_ref, field, value)`` or ``(Model, subject_id, field, value)``."""
    if isinstance(model_or_ref, Ref):
        if value is not _UNSET_MEMBER_ARG:
            raise TypeError(f"tx.{verb}(ref, field, value) takes 3 positional arguments")
        if model_or_ref._model is None:
            raise TypeError(
                f"tx.{verb}({model_or_ref!r}, ...) requires a typed Ref carrying a Subject "
                f"class (construct Ref(Model, {model_or_ref.id!r}) or use a Ref from "
                f"tx.put(...)); for an untyped Ref pass tx.{verb}(Model, ref, field, value)"
            )
        model = cast(type[S], model_or_ref._model)
        subject_id: str | Ref[S] = model_or_ref
        field_name = subject_id_or_field
        member_value = field_or_value
    elif (
        isinstance(model_or_ref, type)
        and issubclass(model_or_ref, Subject)
        and model_or_ref is not Subject
    ):
        if value is _UNSET_MEMBER_ARG:
            raise TypeError(
                f"tx.{verb}({model_or_ref.__name__}, subject_id, field, value) "
                "requires 4 positional arguments"
            )
        model = model_or_ref
        subject_id = subject_id_or_field
        field_name = field_or_value
        member_value = value
    elif isinstance(model_or_ref, Subject):
        raise TypeError(
            f"tx.{verb}() expects a Subject subclass or typed Ref, got "
            f"{type(model_or_ref).__name__} instance (use tx.{verb}(record.ref, field, value))"
        )
    else:
        raise TypeError(
            f"tx.{verb}() expects a Subject subclass or typed Ref, got {model_or_ref!r}"
        )

    if not isinstance(field_name, str) or not field_name.strip():
        raise TypeError(f"tx.{verb}() expects a field name string, got {field_name!r}")
    return model, subject_id, field_name, member_value


def _validate_collection_field(
    verb: str,
    model: type[Subject],
    field_name: str,
) -> SubjectFieldInfo:
    fields = model.subject_fields()
    info = fields.get(field_name)
    if info is None:
        raise TypeError(f"{model.__name__} has no field {field_name!r}")
    if info.cardinality != "many":
        if isinstance(info.field_type, ListType):
            raise TypeError(
                f"{model.__name__}.{field_name} is a single list-valued Claim field "
                "(Field(list_value=True)), not a multi-valued collection; use tx.update() "
                f"instead of tx.{verb}()"
            )
        raise TypeError(
            f"{model.__name__}.{field_name} is a single-valued field (not a collection); "
            f"use tx.update() instead of tx.{verb}()"
        )
    return info


def _coerce_member_value(
    model: type[Subject],
    info: SubjectFieldInfo,
    member_value: Any,
) -> Any:
    if member_value is None:
        raise TypeError(f"{model.__name__}.{info.name}: collection member cannot be None")
    if isinstance(member_value, set):
        raise TypeError(
            f"{model.__name__}.{info.name}: expected a single member value, got set "
            "(use tx.update() to replace the whole collection)"
        )
    if not isinstance(info.field_type, ListType) and isinstance(member_value, (list, tuple)):
        raise TypeError(
            f"{model.__name__}.{info.name}: expected a single member value, got "
            f"{type(member_value).__name__} (use tx.update() to replace the whole collection)"
        )
    return _coerce_single_value(info, member_value, owner=model)


def stage_add_member(
    tx: Tx,
    model_or_ref: type[S] | Ref[S],
    subject_id_or_field: Any,
    field_or_value: Any,
    value: Any = _UNSET_MEMBER_ARG,
    *,
    cite: CiteInput | Sequence[CiteInput] | None = None,
    based_on: Any = None,
    role: WriteRole | None = None,
    expect_absent: bool = False,
) -> Ref[S]:
    """Stage one targeted ``AddChange`` for a multi-valued Subject collection field."""
    from cruxible_client.authoring.tx import (
        _assert_ref_owned,
        _assert_refs_owned_in_value,
        _bare_subject_id,
        _normalize_based_on,
    )

    tx._ensure_open()  # noqa: SLF001
    start_len = len(tx._changes)  # noqa: SLF001
    docs_len = len(tx._docs)  # noqa: SLF001
    active_labels_snapshot = set(tx._active_labels)  # noqa: SLF001

    model, subject_id, field_name, member_value = _resolve_member_call(
        "add_member", model_or_ref, subject_id_or_field, field_or_value, value
    )
    info = _validate_collection_field("add_member", model, field_name)
    kind = model.subject_kind()

    if isinstance(subject_id, Ref):
        _assert_ref_owned(subject_id, owner_tx_id=tx._tx_id)  # noqa: SLF001
        if subject_id.kind != kind:
            raise TypeError(f"expected Ref[{kind}], got {subject_id!r}")

    coerced = _coerce_member_value(model, info, member_value)
    _assert_refs_owned_in_value(coerced, owner_tx_id=tx._tx_id)  # noqa: SLF001

    target: SubjectTarget
    out_ref: Ref[S]
    if (
        isinstance(subject_id, Ref)
        and subject_id._target is not None
        and isinstance(subject_id._target, CreatedSubject)
        and subject_id._target.created in tx._active_labels  # noqa: SLF001
    ):
        target = subject_id._target
        out_ref = subject_id
    elif (
        isinstance(subject_id, Ref)
        and subject_id._pending_key is not None
        and subject_id._pending_key in tx._pending_refs  # noqa: SLF001
    ):
        target = tx._pending_refs[subject_id._pending_key]  # noqa: SLF001
        out_ref = subject_id
    else:
        raw_sid = _bare_subject_id(kind, subject_id)
        label = tx._created_labels.get((kind, raw_sid))  # noqa: SLF001
        if label is not None and label in tx._active_labels:  # noqa: SLF001
            target = CreatedSubject(created=label)
        else:
            target = f"{kind}/{raw_sid}"
        out_ref = Ref(model, raw_sid)

    evidence = tx._resolve_evidence(cite)  # noqa: SLF001
    pins = _normalize_based_on(
        based_on,
        pending_refs=tx._pending_refs,  # noqa: SLF001
        created_labels=tx._created_labels,  # noqa: SLF001
        active_labels=tx._active_labels,  # noqa: SLF001
        owner_tx_id=tx._tx_id,  # noqa: SLF001
    )
    raw_role = role if role is not None else info.spec.effective_role
    effective_role: WriteRole | None = None if raw_role == "derivation" else raw_role
    wire_val = tx._wire_value(info, coerced)  # noqa: SLF001

    tx._changes.append(  # noqa: SLF001
        AddChange(
            subject=target,
            field=info.predicate,
            value=wire_val,
            evidence=evidence,
            based_on=pins,
            role=effective_role,
            expect_absent=expect_absent,
        )
    )
    tx._ensure_claim_because_for_new_changes(  # noqa: SLF001
        start_len,
        docs_len=docs_len,
        active_labels_snapshot=active_labels_snapshot,
    )
    return out_ref


def stage_remove_member(
    tx: Tx,
    model_or_ref: type[S] | Ref[S],
    subject_id_or_field: Any,
    field_or_value: Any,
    value: Any = _UNSET_MEMBER_ARG,
    *,
    reason: WriteRetireReason = "was-rescinded",
    because: str | None = None,
    cite: CiteInput | Sequence[CiteInput] | None = None,
    expect: Any = None,
) -> Ref[S]:
    """Stage one strict targeted ``RetireChange`` for a collection member without client fetches."""
    from cruxible_client.authoring.tx import (
        _assert_ref_owned,
        _assert_refs_owned_in_value,
        _bare_subject_id,
    )

    tx._ensure_open()  # noqa: SLF001
    if cite is not None:
        raise TypeError(
            "tx.remove_member() does not accept cite=; Claim retirements record rationale via "
            "because= and reason= (or tx(because=...)), not citations."
        )

    model, subject_id, field_name, member_value = _resolve_member_call(
        "remove_member", model_or_ref, subject_id_or_field, field_or_value, value
    )
    info = _validate_collection_field("remove_member", model, field_name)
    kind = model.subject_kind()

    if isinstance(subject_id, Ref):
        _assert_ref_owned(subject_id, owner_tx_id=tx._tx_id)  # noqa: SLF001
        if subject_id.kind != kind:
            raise TypeError(f"expected Ref[{kind}], got {subject_id!r}")
        if subject_id.pending:
            raise ValueError(
                "tx.remove_member() targets an accepted Subject, not a pending uncommitted "
                "Ref from tx.put(); commit the creation first"
            )
        if subject_id._target is not None and isinstance(subject_id._target, CreatedSubject):
            existing_ref = tx._existing_label_targets.get(subject_id._target.created)  # noqa: SLF001
            if existing_ref is None:
                raise ValueError(
                    "tx.remove_member() targets an accepted Subject, not a newly created "
                    "Subject from tx.put(); commit the creation first"
                )
            sid = _bare_subject_id(kind, existing_ref)
        else:
            sid = _bare_subject_id(kind, subject_id)
    else:
        sid = _bare_subject_id(kind, subject_id)
        if (kind, sid) in tx._freshly_created:  # noqa: SLF001
            raise ValueError(
                f"tx.remove_member() cannot remove a member from freshly created Subject "
                f"{kind}/{sid} in the same transaction"
            )

    coerced = _coerce_member_value(model, info, member_value)
    _assert_refs_owned_in_value(coerced, owner_tx_id=tx._tx_id)  # noqa: SLF001
    if isinstance(coerced, Ref):
        if coerced.pending:
            raise ValueError(
                "tx.remove_member() cannot remove a pending uncommitted Ref value; "
                "commit the creation first"
            )
        if coerced._target is not None and isinstance(coerced._target, CreatedSubject):
            existing_val_ref = tx._existing_label_targets.get(coerced._target.created)  # noqa: SLF001
            if existing_val_ref is None:
                raise ValueError(
                    "tx.remove_member() cannot remove a newly created Subject value in the "
                    "same transaction"
                )
            wire_val: Any = existing_val_ref
        else:
            wire_val = coerced.canonical
    else:
        wire_val = to_wire_claim_value(info, coerced)

    tx._changes.append(  # noqa: SLF001
        RetireChange(
            target=SlotRef(
                subject=f"{kind}/{sid}",
                field=info.predicate,
                value=wire_val,
            ),
            reason=reason,
            because=because,
            expect=expect,
        )
    )
    return Ref(model, sid)


__all__ = [
    "stage_add_member",
    "stage_remove_member",
]
