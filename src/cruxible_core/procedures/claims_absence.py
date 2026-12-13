"""Coverage-bounded absence inference, using the Claims eligibility and lineage laws."""

from __future__ import annotations

from typing import Any, Callable, Iterable, Literal, NoReturn, Sequence

from cruxible_client.contracts.canonical import Sha256Value, canonical_bytes, typed_digest
from cruxible_client.contracts.claim_evidence import (
    AbsenceWitness,
    CaptureBasis,
    ClaimEvidenceReceipt,
    ClaimsDiagnostic,
    CompletenessReason,
)
from cruxible_client.contracts.claims import NoneClaimObject, claim_artifact_digest
from cruxible_client.contracts.content_memo import seal
from cruxible_client.contracts.errors import ExecutionError
from cruxible_client.contracts.procedures.claims import ClaimsExpectByEnd
from cruxible_client.contracts.procedures.layout_extract import LayoutExtractNode
from cruxible_client.contracts.semantic import SemanticAddress
from cruxible_client.contracts.shapes import ListType, SubjectType
from cruxible_core.procedures.claims_changes import (
    CoreClaimChange,
    CoreReobservationChange,
    CoreRetirementChange,
)
from cruxible_core.procedures.claims_units import (
    ClaimUnitUnresolved,
    ValueTarget,
    claims_item_identity_digest,
    resolve_object,
    resolve_value,
    unit_key,
)
from cruxible_core.procedures.completeness import Completeness, Read


def _source_incomplete_reasons(
    completeness: Completeness,
    extracting: LayoutExtractNode,
    *,
    reference_reads: Sequence[Read],
    expect_reads: Sequence[Read],
    local: Sequence[CompletenessReason],
    listed_complete: bool,
) -> tuple[CompletenessReason, ...]:
    """Why an absence's source read as incomplete: its own lineage's reasons only.

    The enumeration's own read comes first, so the enumerating extract's
    recorded reason (its node's, else its alias's) leads, followed upstream to
    its Capture; then each incomplete value ``expect`` reads, the control
    lineage, and the conditions only this sink judges (``local``).
    """

    # Each read judged as the sink judged it: the enumeration whole, through its records.
    found = dict.fromkeys(
        (
            *completeness.reasons_for(
                reference_reads,
                producers={extracting.as_: extracting.node_id},
                upstream={extracting.as_: (extracting.capture_alias,)},
                records_kept=True,
            ),
            *completeness.reasons_for(expect_reads, extra=local),
        )
    )
    if not found and not listed_complete:
        found[CompletenessReason(node=extracting.as_, kind="incomplete_input")] = None
    return tuple(found)[:20]


def append_absence(
    node: Any,
    *,
    enumeration: LayoutExtractNode,
    executor: Any,
    admission: Any,
    state: Any,
    context: Any,
    resolve: Callable[..., Any],
    values: list[Any],
    tokens: list[Any],
    evidence: list[Any],
    changes: list[Any],
    diagnostics: Any,
    reserve: Callable[[], None],
    identities: list[str],
    within: set[object] | None = None,
    create_target: Callable[[ValueTarget, Any], None] | None = None,
    pend_object: Callable[[int, ValueTarget, Any, dict[str, Any]], None] | None = None,
    creates: Callable[[tuple[str, str]], bool] = lambda _slot: False,
    template_offset: int = 0,
    absence_slots: dict[str, tuple[str, str, str | None]] | None = None,
) -> None:
    """One pass over the enumeration and ``expect``; every Claim read is an indexed slot read.

    The enumeration is the whole output of the extract at the root of
    ``for_each``'s filter/dedupe chain (:func:`absence_enumeration`); it includes
    refused keys, so a duplicate/invalid record cannot be mistaken for a missing
    record. Findings are run-owned; the existing Line routing policy alone
    chooses inbox kinds. Absence obeys ``within`` like every other write: an
    expected Subject outside it is never retired or inverted, only counted.

    An inverse's value resolves as a positive value does (V2): an existing X
    is used; a missing X with ``create: if_absent`` is created by the run's
    one Subject item for it (``create_target``) and the inverse names it by
    key, its identity finalized from lowering (``pend_object``); a missing X
    without ``create`` refuses that item (``value_invalid``), never the run.
    """
    from cruxible_core.procedures.claims_units import (
        coerce_record as _record,
    )
    from cruxible_core.procedures.claims_units import (
        evaluate_record_predicate as _truth,
    )
    from cruxible_core.procedures.execution import (
        _exact_evidence,
        _mentions_item_reference,
        _referenced_reads,
        _RunRefusal,
    )

    def refuse(message: str) -> NoReturn:
        raise _RunRefusal(message.split(":", 1)[0], message, node_id=node.node_id)

    extracting = enumeration
    reference = f"$steps.{extracting.as_}"
    by_end = node.expect if isinstance(node.expect, ClaimsExpectByEnd) else None
    expect_template = node.expect if by_end is None else by_end.ends
    expected = resolve(expect_template)
    # A header field result (V4): present names its value; absent or invalid
    # leaves the Subjects expected unknown, so the source is incomplete.
    expect_unknown = False
    if isinstance(expected, dict) and expected.get("tag") in {"present", "absent", "invalid"}:
        if expected["tag"] == "present":
            expected = expected.get("value")
        else:
            expected, expect_unknown = [], True
    if by_end is not None and isinstance(expected, list):
        # Each end may be a field result too (``[$steps.listed.header.inventory]``).
        ends_named: list[object] = []
        for row in expected:
            if isinstance(row, dict) and row.get("tag") in {"present", "absent", "invalid"}:
                if row["tag"] != "present":
                    expect_unknown = True
                    continue
                row = row.get("value")
            ends_named.append(row)
        expected = ends_named
    listed = resolve(reference)
    if not isinstance(expected, list):
        refuse("claims_absence_invalid: expect must be a Subject list")
    if isinstance(listed, dict) and isinstance(listed.get("results"), list):
        enumerated = listed["results"]
    else:
        selected_records = listed.get("records") if isinstance(listed, dict) else listed
        if not isinstance(selected_records, list):
            refuse("claims_absence_invalid: enumeration must retain typed records/results")
        enumerated = [
            item
            if isinstance(item, dict)
            and item.get("tag") in {"record", "invalid_record", "duplicate"}
            else {"tag": "record", "record": _record(item, index, "enumeration")}
            for index, item in enumerate(selected_records)
        ]
    own = _exact_evidence(
        [reference, expect_template], state=state, node_id=node.node_id, field="absence"
    )
    # The root must be proven over the SAME closure the item's manifest records
    # (``own``: reference and ``expect`` both), not a narrower one -- otherwise
    # the receipt it cites could name a Capture delivery's wider closure check
    # (D-R37 d1) cannot independently prove a root for.
    captures = {t.digest for t in own if t.slot in {"produced_capture", "admitted_capture"}}
    from cruxible_core.procedures.terminal_dependencies import capture_root

    called = state.outputs.get(extracting.capture_alias)
    if (
        extracting.capture_alias in state.glob_lists
        and isinstance(called, dict)
        and called.get(extracting.capture_field) == []
    ):
        # A glob that matched nothing (D-R41) enumerates no Capture; a glob never
        # judges absence anyway, so the source is incomplete and nothing retires.
        diagnostics.add(
            ClaimsDiagnostic(
                kind="incomplete_source",
                target=node.node_id,
                problem="source_incomplete",
                source_incomplete=True,
                incomplete_reasons=(
                    CompletenessReason(
                        node=extracting.node_id,
                        kind="glob_enumeration",
                        inputs=(extracting.capture_alias,),
                    ),
                ),
            )
        )
        return
    members = _list_members(extracting, state, captures, node_id=node.node_id)
    root = (
        capture_root(captures, state.derivations, cache=state.capture_root_cache)
        if members is None
        else members[0]
    )
    if root is None:
        refuse(
            "claims_absence_invalid: enumeration needs exactly one root Capture "
            "(one Capture, or one derived from all the others)"
        )
    capture = root
    logical_source = context.logical_source(capture)
    if logical_source is None:
        refuse("claims_absence_invalid: enumeration Capture has no logical source")
    if members is not None and any(
        context.logical_source(member) != logical_source for member in members
    ):
        refuse("claims_absence_invalid: the enumeration's Captures name different logical sources")
    from cruxible_client.contracts.procedures.extract import EXTRACTOR_VERSIONS
    from cruxible_core.procedures.claims_terminal import _receipt_extract_digest
    from cruxible_core.procedures.extract import extract_spec as resolved_extract_spec

    contract = executor.capture_contracts.get(state.capture_contracts.get(capture, ""))
    if contract is None or contract.decoding is None:
        refuse("claims_absence_invalid: enumeration CaptureKind decoding is unavailable")
    # The witness digests the enumeration's one resolved spec, under the kind it read.
    pinned = (
        None
        if extracting.row is None or executor.contract_resolver is None
        else executor.contract_resolver(extracting.row)
    )
    extract_spec = _receipt_extract_digest(resolved_extract_spec(extracting, contract, pinned))
    extractor = EXTRACTOR_VERSIONS[contract.decoding.format]
    check = state.extraction_checks.get(extracting.as_)
    by_subject: dict[str, list[dict[str, Any]]] = {}
    refused: set[str] = set()
    keys = []
    invalid_enumeration = key_unresolved = False
    for arm in enumerated:
        if not isinstance(arm, dict):
            refuse("claims_absence_invalid: malformed enumeration arm")
        if arm.get("tag") != "record":
            invalid_enumeration = True
            state.completeness.note(
                extracting.node_id,
                "duplicate_key" if arm.get("tag") == "duplicate" else "invalid_record",
            )
        if arm.get("tag") == "invalid_record":
            # A refused record has no key to name a Subject by (D-R40): the
            # enumeration is already incomplete, and it never names a deletion.
            continue
        record = arm.get("record") if arm.get("tag") == "record" else arm
        if not isinstance(record, dict):
            continue
        try:
            key = resolve(node.subject.key, record)
            keys.append(record.get("key") or key)
            subject = context.subject(node.subject.kind, key)
        except (ExecutionError, ValueError, KeyError, TypeError):
            invalid_enumeration = key_unresolved = True
            continue  # unknown key taints lineage; it never authorizes a deletion
        if subject is None:
            continue
        path = subject.artifact_path
        if arm.get("tag") != "record":
            refused.add(path)
            invalid_enumeration = True
        else:
            by_subject.setdefault(path, []).append(record)

    def expected_subject(row: object) -> Any:
        if isinstance(row, str):
            return context.reference(node.subject.kind, row)
        if isinstance(row, dict):
            reference = row.get("path", row.get("subject_path", row.get("subject_id")))
            if isinstance(reference, str):
                return context.reference(node.subject.kind, reference)
            return context.subject(node.subject.kind, row.get("key", row))
        return None

    expects: dict[str, tuple[Any, Any]] = {}
    if by_end is not None:
        expects = _pairs_by_end(
            node, by_end, expected, context=context, creates=creates, refuse=refuse
        )
    for row in expected if by_end is None else ():
        try:
            subject = expected_subject(row)
        except ValueError as exc:
            refuse(f"claims_absence_invalid: {exc}")
        if subject is None:
            refuse("claims_absence_invalid: expect names an unresolved Subject")
        expects[subject.artifact_path] = (subject, row)
    if extracting.only_keys is not None:
        selected = resolve(extracting.only_keys)
        if not isinstance(selected, list):
            refuse("claims_absence_invalid: only_keys must be a key list")
        allowed = set()
        for key in selected:
            subject = context.subject(node.subject.kind, key)
            if subject is not None:
                allowed.add(subject.artifact_path)
        if not expects.keys() <= allowed:
            refuse("claims_expect_outside_only_keys: expect must be a subset of only_keys")
    expect_reads = _referenced_reads(expect_template)
    reference_reads = _referenced_reads(reference)
    listed_complete = listed.get("complete", True) if isinstance(listed, dict) else True
    complete = (
        (check is None or check.held)
        and not expect_unknown
        and not invalid_enumeration
        # A glob names the files that exist now (D-R41): an extract straight over
        # one never judges absence, so a file it no longer matches retires nothing.
        and extracting.capture_alias not in state.glob_lists
        and listed_complete
        and (
            state.completeness.at_sink(expect_reads)
            and state.completeness.reads_complete(reference_reads, records_kept=True)
        )
    )
    witness = None
    if complete:
        witness = AbsenceWitness(
            run_id=admission.run_id,
            procedure_digest=admission.procedure_artifact_digest,
            node_id=node.node_id,
            capture=capture,
            members=() if members is None or len(members) < 2 else members,
            extract_spec=extract_spec,
            extractor=extractor,
            logical_source=logical_source,
            complete_when=check,
            enumerated_key_digest=typed_digest(
                Sha256Value, "cruxible-enumerated-keys-v1", {"keys": keys}
            ).tagged,
            expect_coordinate=admission.accepted_coordinate,
        )
        seal(witness)
    if not complete:
        local: list[CompletenessReason] = []
        if check is not None and not check.held:
            local.append(CompletenessReason(node=extracting.node_id, kind="count_mismatch"))
        if key_unresolved:
            local.append(CompletenessReason(node=extracting.node_id, kind="invalid_record"))
        if expect_unknown:
            local.append(
                CompletenessReason(
                    node=node.node_id,
                    kind="expect_unknown",
                    inputs=tuple(dict.fromkeys(alias for alias, _ in expect_reads))[:20],
                )
            )
        if extracting.capture_alias in state.glob_lists:
            local.append(
                CompletenessReason(
                    node=extracting.node_id,
                    kind="glob_enumeration",
                    inputs=(extracting.capture_alias,),
                )
            )
        diagnostics.add(
            ClaimsDiagnostic(
                kind="incomplete_source",
                target=node.node_id,
                problem="source_incomplete",
                source_incomplete=True,
                incomplete_reasons=_source_incomplete_reasons(
                    state.completeness,
                    extracting,
                    reference_reads=reference_reads,
                    expect_reads=expect_reads,
                    local=local,
                    listed_complete=listed_complete,
                ),
            )
        )
    seen_findings = state.absence_findings
    seen_changes: set[tuple[str, int, bytes, bytes]] = set()
    receipts: dict[int, ClaimEvidenceReceipt] = {}

    def finding(claim: Any, ct: Any, reason: Literal["record_absent", "field_absent"]) -> None:
        if claim is None:
            # No held Claim to flag: incomplete_source explains a skipped initial inverse.
            return
        identity = claim.identity.name
        if identity in seen_findings:
            return
        seen_findings.add(identity)
        diagnostics.add(
            ClaimsDiagnostic(
                kind="claim_not_in_source",
                target=identity,
                claim=claim.identity.name,
                subject=subject.artifact_path,
                claim_type=ct.predicate,
                qualifier=claim.statement.qualifier,
                logical_source=logical_source,
                capture=capture,
                extract_spec=extract_spec,
                reason=reason,
                source_incomplete=not complete,
                problem="source_incomplete" if not complete else None,
            )
        )

    def held_identity(subject: Any, ct: Any, claim: Any) -> str:
        """A held Claim's item identity: the one its positive or inverse write had (g1)."""

        return claims_item_identity_digest(
            node_id=node.node_id,
            subject=subject,
            claim_type=ct,
            qualifier=claim.statement.qualifier,
            obj=claim.statement.object,
            context=context,
        )

    def append(change: Any, receipt: Any, value: Any, identity: str) -> None:
        reserve()
        changes.append(change)
        identities.append(identity)
        evidence.append(receipt)
        tokens.append(own)
        values.append(value)

    for path, (subject, expect_row) in expects.items():
        if within is not None and path not in within:
            state.completeness.expect_outside_within += 1
            continue
        if path in refused:
            continue
        records = by_subject.get(path, [])
        for index, mapping in enumerate(node.claims):
            if mapping.when_absent == "keep":
                continue
            if not records and any(
                predicate is not None
                and not _mentions_item_reference(predicate)
                and _truth(predicate, {"key": expect_row, "fields": {}}, state.parameters) != "true"
                for predicate in (node.where, mapping.when)
            ):
                continue
            ct = context.claim_type(mapping.claim_type.target.name)
            if ct is None:
                refuse("claims_absence_invalid: ClaimType unavailable")
            role = mapping.role or ct.default_role
            replaces = ct.precedence.replacements(role, mapping.replaces)
            qualifier_dynamic = _mentions_item_reference(mapping.qualifier)
            slots: Iterable[tuple[Any, list[Any], Sequence[Any]]]
            if qualifier_dynamic:
                grouped: dict[bytes, tuple[Any, list[Any], list[Any]]] = {}
                for record in records:
                    q = resolve(mapping.qualifier, record)
                    if isinstance(q, dict) and q.get("tag") == "invalid":
                        grouped = {}
                        break  # the ordinary mapping reports the invalid qualifier
                    q = (
                        q.get("value")
                        if isinstance(q, dict) and q.get("tag") in {"present", "absent"}
                        else q
                    )
                    grouped.setdefault(canonical_bytes(q), (q, [], []))[1].append(record)
                else:
                    for claim in context.slots(subject, ct.predicate):
                        q = claim.statement.qualifier
                        grouped.setdefault(canonical_bytes(q), (q, [], []))[2].append(claim)
                slots = grouped.values()
            else:
                qualifier = resolve(mapping.qualifier)
                slots = ((qualifier, records, context.slot(subject, ct.predicate, qualifier)),)
            for qualifier, slot_records, held in slots:
                # A source row that was filtered, invalid or merely evaluated false
                # suppresses absence. A many-valued slot is checked per held unit.
                field_absent = False
                suppressed = False
                present_values = []
                present_units: set[bytes] = set()
                for record in slot_records:
                    raw = resolve(mapping.value, record)
                    if (
                        node.where is not None
                        and _truth(node.where, record, state.parameters) != "true"
                    ):
                        suppressed = True
                        break
                    if (
                        mapping.when is not None
                        and _truth(mapping.when, record, state.parameters) != "true"
                    ):
                        suppressed = True
                        break
                    if isinstance(raw, dict) and raw.get("tag") == "invalid":
                        suppressed = True
                        break
                    if isinstance(raw, dict) and raw.get("tag") == "absent":
                        field_absent = True
                    else:
                        trusted = isinstance(raw, dict) and raw.get("tag") == "present"
                        raw_val = raw.get("value") if trusted else raw
                        if (
                            ct.cardinality == "many"
                            and isinstance(raw_val, list)
                            and not isinstance(ct.value, ListType)
                        ):
                            if not raw_val:
                                field_absent = True
                            else:
                                for elem in raw_val:
                                    present_values.append((elem, trusted))
                        else:
                            present_values.append((raw_val, trusted))
                if not suppressed:
                    # Presence comes from the enumeration, independent of for_each,
                    # within, write admission, metadata and per-value completeness.
                    for raw_value, trusted in present_values:
                        obj = resolve_object(raw_value, ct, context, executor, trusted=trusted)
                        if obj is None:
                            suppressed = True
                            break
                        try:
                            present_units.add(unit_key(obj, ct, context))
                        except ClaimUnitUnresolved:
                            suppressed = True
                            break
                    for record in slot_records:
                        if any(
                            isinstance(resolve(metadata, record), dict)
                            and resolve(metadata, record).get("tag") == "invalid"
                            for metadata in (mapping.effective_from, mapping.effective_until)
                        ):
                            suppressed = True
                            break
                if suppressed:
                    continue
                if slot_records and present_values:
                    # A present value is handled by the ordinary eligibility law;
                    # a one-valued slot cannot also be absent.
                    if ct.cardinality == "one":
                        continue
                elif slot_records and not field_absent:
                    continue
                reason: Literal["field_absent", "record_absent"] = (
                    "field_absent" if field_absent and not present_values else "record_absent"
                )
                if (
                    ct.cardinality == "one"
                    and mapping.when_absent in {"mirror", "inverse"}
                    and len([c for c in held if c.statement.role in replaces]) > 1
                ):
                    diagnostics.add(
                        ClaimsDiagnostic(kind="slot_contested", target=f"{path}:{ct.predicate}")
                    )
                    for claim in held:
                        finding(claim, ct, reason)
                    continue
                blocked_units = set()
                if mapping.when_absent == "inverse":
                    # An inverse unit another role or source holds is never overwritten.
                    blocked_units = {
                        unit_key(c.statement.object.model_dump(mode="json"), ct, context)
                        for c in held
                        if c.statement.role not in replaces
                        or not any(
                            context.logical_source(cap) == logical_source
                            for cap in c.backing.capture_digests
                        )
                    }
                candidates = list(held)
                if not candidates and mapping.when_absent == "inverse":
                    if present_values:
                        continue
                    candidates = [None]
                for claim in candidates:
                    if (
                        mapping.when_absent == "mirror"
                        and claim is not None
                        and isinstance(claim.statement.object, NoneClaimObject)
                    ):
                        continue  # a held inverse agrees with the absence; mirror only retires
                    if claim is not None and ct.cardinality == "many":
                        try:
                            held_unit = unit_key(claim.statement.object, ct, context)
                        except ClaimUnitUnresolved:
                            refuse(
                                "claims_inverse_unit_unresolved: held object key cannot be resolved"
                            )
                        if held_unit in present_units:
                            continue
                    if mapping.when_absent == "surface" or not complete:
                        if not complete and mapping.when_absent in {"mirror", "inverse"}:
                            state.completeness.skipped += 1
                        finding(claim, ct, reason)
                        continue
                    if (
                        claim is not None
                        and isinstance(claim.statement.object, NoneClaimObject)
                        and claim.statement.role not in replaces
                    ):
                        diagnostics.same += 1
                        continue
                    if (
                        claim is not None
                        and blocked_units
                        and unit_key(claim.statement.object.model_dump(mode="json"), ct, context)
                        in blocked_units
                    ):
                        finding(claim, ct, reason)
                        continue
                    if claim is not None and claim.statement.role not in replaces:
                        finding(claim, ct, reason)
                        continue
                    if (
                        claim is not None
                        and mapping.when_absent in {"mirror", "inverse"}
                        and not any(
                            context.logical_source(c) == logical_source
                            for c in claim.backing.capture_digests
                        )
                    ):
                        finding(claim, ct, reason)
                        continue
                    assert witness is not None
                    flat_index = template_offset + index
                    if flat_index not in receipts:
                        receipts[flat_index] = ClaimEvidenceReceipt(
                            node_id=node.node_id,
                            template=flat_index,
                            procedure_digest=admission.procedure_artifact_digest,
                            value=CaptureBasis(capture_digest=capture),
                            absence=witness,
                        )
                        seal(receipts[flat_index])
                    receipt = receipts[flat_index]
                    if mapping.when_absent == "mirror":
                        # One meaning per word: mirror only retires, whatever the type declares.
                        if claim is not None:
                            if absence_slots is not None:
                                absence_slots[claim.identity.name] = (
                                    subject.artifact_path,
                                    ct.predicate,
                                    claim.statement.qualifier,
                                )
                            append(
                                CoreRetirementChange(
                                    rationale="Complete source no longer contains this Claim.",
                                    claim_id=claim.identity.name,
                                    artifact_digest=claim_artifact_digest(claim).tagged,
                                    claim_type=ct.predicate,
                                    witness=witness,
                                ),
                                receipt,
                                {"retire": claim.identity.name, "template": flat_index},
                                held_identity(subject, ct, claim),
                            )
                        continue
                    if ct.inverse is None:
                        continue
                    inverse: dict[str, Any] = {"kind": "none"}
                    created_target: ValueTarget | None = None
                    if ct.inverse.key.kind != "slot":
                        obj = claim.statement.object if claim is not None else None
                        if isinstance(obj, NoneClaimObject):
                            inverse["of"] = (
                                None if obj.of is None else obj.of.model_dump(mode="json")
                            )
                        elif obj is not None:
                            if ct.inverse.key.kind == "object_key":
                                address = getattr(obj, "address", None)
                                key_claims: Sequence[Any] = (
                                    ()
                                    if address is None
                                    else context.slot(address, ct.inverse.key.predicate, None)
                                )
                                if len(key_claims) != 1:
                                    refuse(
                                        "claims_absence_invalid: inverse object key is unresolved"
                                    )
                                inverse["of"] = key_claims[0].statement.object.model_dump(
                                    mode="json"
                                )
                            else:
                                inverse["of"] = obj.model_dump(mode="json")
                        else:
                            raw = resolve(mapping.value)
                            if isinstance(ct.value, SubjectType) or (
                                isinstance(raw, dict) and raw.get("kind")
                            ):
                                named_object, value_target = resolve_value(
                                    raw, ct, context, executor
                                )
                                if named_object is None:
                                    # A missing X without create, or an invalid or
                                    # ambiguous one: this item only, as a positive.
                                    diagnostics.add(
                                        ClaimsDiagnostic(
                                            kind="extract_refused",
                                            target=f"{path}:{ct.predicate}",
                                            field=str(mapping.value),
                                            problem="value_invalid",
                                        )
                                    )
                                    continue
                                if value_target is not None and value_target.parts:
                                    # A pair the run would create holds no unit yet.
                                    refuse(
                                        "claims_absence_invalid: an inverse names a pair "
                                        "Subject that does not exist; create it first"
                                    )
                                if value_target is not None:
                                    created_target = value_target
                                    inverse["of"] = (
                                        {
                                            "kind": "literal",
                                            "value": _key_part(
                                                value_target, ct.inverse.key.predicate
                                            ),
                                        }
                                        if ct.inverse.key.kind == "object_key"
                                        else named_object
                                    )
                                elif ct.inverse.key.kind == "object_key":
                                    named = SemanticAddress.model_validate(named_object["address"])
                                    held_keys = context.slot(named, ct.inverse.key.predicate, None)
                                    if (
                                        len(held_keys) != 1
                                        or held_keys[0].statement.object.kind != "literal"
                                    ):
                                        refuse(
                                            "claims_absence_invalid: "
                                            "inverse object key is unresolved"
                                        )
                                    inverse["of"] = held_keys[0].statement.object.model_dump(
                                        mode="json"
                                    )
                                else:
                                    inverse["of"] = named_object
                            elif raw is not None and not isinstance(raw, dict):
                                inverse["of"] = {"kind": "literal", "value": raw}
                            if "of" not in inverse:
                                refuse("claims_absence_invalid: inverse unit cannot be resolved")
                    unit = (path, index, canonical_bytes(qualifier), canonical_bytes(inverse))
                    if unit in seen_changes:
                        if claim is not None and not isinstance(
                            claim.statement.object, NoneClaimObject
                        ):
                            if absence_slots is not None:
                                absence_slots[claim.identity.name] = (
                                    subject.artifact_path,
                                    ct.predicate,
                                    claim.statement.qualifier,
                                )
                            append(
                                CoreRetirementChange(
                                    rationale="Complete source no longer "
                                    "contains this inverse unit.",
                                    claim_id=claim.identity.name,
                                    artifact_digest=claim_artifact_digest(claim).tagged,
                                    claim_type=ct.predicate,
                                    witness=witness,
                                ),
                                receipt,
                                {"retire": claim.identity.name, "template": flat_index},
                                held_identity(subject, ct, claim),
                            )
                        continue
                    seen_changes.add(unit)
                    if claim is not None and isinstance(claim.statement.object, NoneClaimObject):
                        diagnostics.same += 1
                        if absence_slots is not None:
                            absence_slots[claim.identity.name] = (
                                subject.artifact_path,
                                ct.predicate,
                                claim.statement.qualifier,
                            )
                        # Every complete run reconfirms a held absence: one small
                        # per-Claim record, at this run's call (the 0.5.0
                        # fallback, maintainer ruling 2026-11-16).
                        append(
                            CoreReobservationChange(
                                rationale="Re-confirmed complete source absence.",
                                claim_id=claim.identity.name,
                                artifact_digest=claim_artifact_digest(claim).tagged,
                                value=inverse,
                            ),
                            receipt,
                            {"absence": path, "template": flat_index, "unit": inverse},
                            held_identity(subject, ct, claim),
                        )
                        continue
                    if created_target is not None:
                        if create_target is None:
                            refuse("claims_absence_invalid: inverse unit cannot be resolved")
                        create_target(created_target, own)
                    append(
                        CoreClaimChange.model_validate(
                            {
                                "statement": {
                                    "subject": subject.model_dump(mode="json"),
                                    "predicate": ct.predicate,
                                    "object": inverse,
                                    "role": role,
                                    "qualifier": claim.statement.qualifier
                                    if claim is not None
                                    else qualifier,
                                },
                                "rationale": "Complete source establishes the declared inverse.",
                                "predecessor": None if claim is None else claim.identity.name,
                            }
                        ),
                        receipt,
                        {"absence": path, "template": flat_index, "unit": inverse},
                        claims_item_identity_digest(
                            node_id=node.node_id,
                            subject=subject,
                            claim_type=ct,
                            qualifier=claim.statement.qualifier if claim is not None else qualifier,
                            obj=inverse,
                            context=context,
                        ),
                    )
                    if created_target is not None and pend_object is not None:
                        # Named by key until lowering lands it (D-R37 g1).
                        pend_object(
                            len(identities) - 1,
                            created_target,
                            subject,
                            {
                                "claim_type": ct,
                                "qualifier": claim.statement.qualifier
                                if claim is not None
                                else qualifier,
                                "obj": inverse,
                                "context": context,
                            },
                        )


def _pairs_by_end(
    node: Any,
    by_end: ClaimsExpectByEnd,
    ends: Sequence[object],
    *,
    context: Any,
    creates: Callable[[tuple[str, str]], bool],
    refuse: Callable[[str], NoReturn],
) -> dict[str, tuple[Any, Any]]:
    """The pairs absence judges for ``expect: {by, ends}``: each end's current units.

    Each end resolves by the one text order (V4) under the ``by`` part's kind,
    or by a structured row's path or key. One ``pair_units`` seek per end
    proposes the pairs whose ``by`` end it is and that hold a live fact of a
    ClaimType some non-``keep`` template judges: a historical shell holds no
    row and costs nothing. A proposed pair is only a candidate; the caller judges
    it from its own Claims. An end that names no Subject refuses, as ``expect``
    does, unless this run creates it (a first import): it holds no pair yet.
    An ambiguous end refuses.
    """

    from cruxible_client.contracts.subject_kinds import key_predicate

    declared = context._declared(node.subject.kind)
    part = key_predicate(declared, by_end.by)
    end_kind = None if part is None else context._end_kinds(declared).get(part)
    if part is None or end_kind is None:
        refuse(
            "claims_absence_invalid: expect.by must name a Subject-valued key part of "
            + node.subject.kind
        )
    # The ClaimTypes of the templates that judge absence. A ClaimType a keep
    # template also uses (another qualifier, say) is still judged by the others.
    predicates = tuple(
        sorted(
            {
                mapping.claim_type.target.name
                for mapping in node.claims
                if mapping.when_absent != "keep"
            }
        )
    )
    end_keys = context._declared(end_kind).keys
    found: dict[str, tuple[Any, Any]] = {}
    for row in ends:
        try:
            if isinstance(row, str):
                end = context.reference(end_kind, row)
                spelled: object = {end_keys[0]: row} if len(end_keys) == 1 else None
            elif isinstance(row, dict) and isinstance(
                row.get("path", row.get("subject_path")), str
            ):
                end = context.reference(end_kind, row.get("path", row.get("subject_path")))
                spelled = None
            elif isinstance(row, dict):
                spelled = row.get("key", row)
                end = context.subject(end_kind, spelled)
            else:
                refuse("claims_absence_invalid: expect.ends names a Subject by text or row")
        except ValueError as exc:
            refuse(f"claims_absence_invalid: {exc}")
        if end is None:
            target = None
            if isinstance(spelled, dict):
                try:
                    target = context.named(end_kind, spelled).target
                except ValueError:
                    target = None
            if target is not None and creates(target.slot):
                continue  # created by this run: no pair of it exists yet
            refuse("claims_absence_invalid: expect.ends names an unresolved Subject")
        for pair in context.pair_candidates(end, part, predicates):
            found.setdefault(pair, (SemanticAddress.whole_artifact(pair), row))
    return found


def _list_members(
    extracting: LayoutExtractNode, state: Any, captures: set[str], *, node_id: str
) -> tuple[str, ...] | None:
    """The members of the Capture list an enumeration reads, or ``None`` for one Capture.

    Absence over a list cites every member (D-R37 a6), and only those: the
    enumeration's closure must hold exactly the list's Captures. Whether
    each member is complete is the extract's completeness, which a dropped
    member already makes incomplete.
    """

    from cruxible_core.procedures.execution import _RunRefusal

    call = state.outputs.get(extracting.capture_alias)
    held = call.get(extracting.capture_field) if isinstance(call, dict) else None
    if not isinstance(held, list):
        return None
    members = tuple(item for item in held if isinstance(item, str))
    if not members or len(members) != len(held) or set(members) != captures:
        raise _RunRefusal(
            "claims_absence_invalid",
            "claims_absence_invalid: an enumeration over a Capture list cites exactly the "
            "list's members",
            node_id=node_id,
        )
    return members


def _key_part(target: ValueTarget, predicate: str) -> object:
    """The value of ``target``'s key part ``predicate``: an object_key inverse's unit."""

    for name, value in target.key:
        if name == predicate:
            return value
    raise ClaimUnitUnresolved("The inverse object key is not a key part of its kind.")
