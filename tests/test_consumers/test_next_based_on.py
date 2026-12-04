"""A judgment pins the observation it rests on (``based-on``, compiler revision 74).

The pin is provenance: revising or retiring the observation never carries or
retires the judgment. ``next`` lists the judgment as ``claim_dependency_stale``
until it is revised to pin the observation's current version, drops the pin,
or is retired. The incremental rows equal the fold's at every step.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.claims import (
    BASED_ON_CLAIM_PIN_ROLE,
    claim_artifact_digest,
    claim_path,
    parse_claim,
)
from cruxible_core.consumers.next import facts
from tests.core_support._pair_world import (
    AFFECTED_BY,
    APP_EXPOSURE,
    COMPONENT,
    INVENTORY,
    OCCURRENCE,
    VULN,
    accepted,
    create,
    head_tree,
    pair_world,
    write,
)
from tests.test_consumers.test_next_queue import _assert_equivalent, _drain, _served

AT = datetime.fromisoformat("2026-11-07T00:00:00+00:00")


def _claim(outcome: Any, field: str) -> str:
    return next(
        item.claim.removeprefix("Claim:")
        for item in outcome.changes
        if item.op == "set" and item.field == field
    )


def _stale(instance: Any) -> list[Any]:
    _drain(instance, AT)
    found = _served(instance, AT)
    assert found is not None
    return [item for item in found.rows if item.reason == "claim_dependency_stale"]


def _check(instance: Any) -> None:
    _assert_equivalent(instance, AT)
    assert facts.stored_tables(instance) == facts.rebuilt_tables(instance, at=AT)


def _read(instance: Any, claim_id: str) -> Any:
    from cruxible_client.contracts.claim_handles import CLAIM_FULL_RE
    from cruxible_core.service.claims.claim_refs import resolve_claim_ref

    bare = claim_id.removeprefix("Claim:")
    full = (
        bare
        if CLAIM_FULL_RE.fullmatch(bare)
        else resolve_claim_ref(
            instance, instance.accepted_coordinate(), claim_id, require_live=False
        ).claim_id
    )
    path = claim_path(full)
    return parse_claim(head_tree(instance)[path], path=path)


def _based_on(instance: Any, claim_id: str) -> dict[str, str]:
    from cruxible_client.contracts.claim_handles import short_claim_id

    return {
        short_claim_id(pin.target.name): pin.artifact_digest
        for pin in _read(instance, claim_id).pins
        if pin.role == BASED_ON_CLAIM_PIN_ROLE
    }


def _world(tmp_path: Path) -> tuple[Any, str, str, str]:
    """An occurrence's scope (an observation) and an app-level judgment based on it."""

    instance = pair_world(tmp_path)
    built = accepted(
        write(
            instance,
            create("c", COMPONENT, "pkg:maven/log4j-core@2.14.1"),
            create("i", INVENTORY, "web"),
            create("v", VULN, "CVE-2021-44832"),
            create("o", OCCURRENCE, {"inventory": {"created": "i"}, "component": {"created": "c"}}),
            {"op": "set", "subject": {"created": "o"}, "field": "scope", "value": "required"},
            create(
                "a",
                APP_EXPOSURE,
                {"occurrence": {"created": "o"}, "vulnerability": {"created": "v"}},
            ),
        )
    )
    scope = _claim(built, "scope")
    exposure = next(
        item.subject
        for item in built.changes
        if item.op == "create" and item.subject and item.subject.startswith(APP_EXPOSURE)
    )
    occurrence = next(
        item.subject
        for item in built.changes
        if item.op == "create" and item.subject and item.subject.startswith(OCCURRENCE)
    )
    judged = accepted(
        write(
            instance,
            {
                "op": "set",
                "subject": exposure,
                "field": "justification",
                "value": "vulnerable_code_not_in_execute_path",
                "based_on": [scope],
            },
        )
    )
    return instance, scope, _claim(judged, "justification"), occurrence


def test_a_judgment_pins_its_observation_and_resurfaces_when_it_is_revised(
    tmp_path: Path,
) -> None:
    instance, scope, judgment, occurrence = _world(tmp_path)
    assert _based_on(instance, judgment) == {
        scope: claim_artifact_digest(_read(instance, scope)).tagged
    }
    assert _stale(instance) == []
    _check(instance)

    # The observation is revised: the judgment stays live and resurfaces.
    accepted(
        write(instance, {"op": "set", "subject": occurrence, "field": "scope", "value": "optional"})
    )
    _assert_equivalent(instance, AT)  # behind: derived on read, as the fold folds
    (row,) = _stale(instance)
    from cruxible_client.contracts.claim_handles import short_claim_id

    assert short_claim_id(row.subject_identity) == f"Claim:{judgment}"
    assert tuple(short_claim_id(r) for r in row.related_identities) == (f"Claim:{scope}",)
    (entry,) = row.detail["stale_inputs"]
    assert entry["pin_role"] == BASED_ON_CLAIM_PIN_ROLE
    assert entry["used_artifact_digest"] != entry["current_artifact_digest"]
    assert entry["current_artifact_digest"] == claim_artifact_digest(_read(instance, scope)).tagged
    assert _read(instance, judgment).lifecycle.state == "live"
    _check(instance)

    # Re-affirmed against the current observation: the row clears.
    accepted(
        write(
            instance,
            {
                "op": "set",
                "subject": _read(instance, judgment)
                .statement.subject.artifact_path.removeprefix("subjects/")
                .removesuffix(".json"),
                "field": "justification",
                "value": "vulnerable_code_not_in_execute_path",
                "based_on": [scope],
            },
        )
    )
    assert _based_on(instance, judgment) == {
        scope: claim_artifact_digest(_read(instance, scope)).tagged
    }
    assert _stale(instance) == []
    _check(instance)


def test_retiring_the_observation_never_retires_the_judgment(tmp_path: Path) -> None:
    instance, scope, judgment, _occurrence = _world(tmp_path)
    outcome = accepted(write(instance, {"op": "retire", "target": scope, "reason": "was-wrong"}))
    retired = {item.claim for item in outcome.changes if item.op == "retire"}
    assert retired == {f"Claim:{scope}"} or retired == {scope}
    assert _read(instance, scope).lifecycle.state == "retired"
    assert _read(instance, judgment).lifecycle.state == "live"
    rows = _stale(instance)
    based = [
        row
        for row in rows
        if any(
            item.get("pin_role") == BASED_ON_CLAIM_PIN_ROLE for item in row.detail["stale_inputs"]
        )
    ]
    from cruxible_client.contracts.claim_handles import short_claim_id

    (row,) = based
    assert short_claim_id(row.subject_identity) == f"Claim:{judgment}"
    _check(instance)

    # Dropping the pin clears the based-on entry; the Claim keeps its value.
    subject = (
        _read(instance, judgment)
        .statement.subject.artifact_path.removeprefix("subjects/")
        .removesuffix(".json")
    )
    accepted(
        write(
            instance,
            {
                "op": "set",
                "subject": subject,
                "field": "justification",
                "value": "vulnerable_code_not_in_execute_path",
                "based_on": [],
            },
        )
    )
    assert _based_on(instance, judgment) == {}
    assert not any(
        item.get("pin_role") == BASED_ON_CLAIM_PIN_ROLE
        for row in _stale(instance)
        for item in row.detail["stale_inputs"]
    )
    _check(instance)


def test_an_omitted_based_on_keeps_the_pins_a_revision_carries(tmp_path: Path) -> None:
    instance, scope, judgment, occurrence = _world(tmp_path)
    pinned = _based_on(instance, judgment)
    accepted(
        write(instance, {"op": "set", "subject": occurrence, "field": "scope", "value": "optional"})
    )
    subject = (
        _read(instance, judgment)
        .statement.subject.artifact_path.removeprefix("subjects/")
        .removesuffix(".json")
    )
    accepted(
        write(
            instance,
            {
                "op": "set",
                "subject": subject,
                "field": "justification",
                "value": "component_not_present",
            },
        )
    )
    # A new value without based_on keeps the stale pin, so next keeps asking.
    assert _based_on(instance, judgment) == pinned
    from cruxible_client.contracts.claim_handles import short_claim_id

    (row,) = _stale(instance)
    assert short_claim_id(row.subject_identity) == f"Claim:{judgment}"
    _check(instance)


@pytest.mark.parametrize("case", ["missing", "retired", "self"])
def test_based_on_refuses_a_target_that_is_not_a_live_other_claim(
    tmp_path: Path, case: str
) -> None:
    instance, scope, judgment, _occurrence = _world(tmp_path)
    subject = (
        _read(instance, judgment)
        .statement.subject.artifact_path.removeprefix("subjects/")
        .removesuffix(".json")
    )
    if case == "retired":
        accepted(write(instance, {"op": "retire", "target": scope, "reason": "was-wrong"}))
        target, code = scope, "cruxible.authoring.based_on_retired"
    elif case == "missing":
        target, code = "CLM-" + "ab" * 16, "cruxible.authoring.based_on_not_found"
    else:
        target, code = judgment, "cruxible.authoring.based_on_self"
    before = instance.accepted_coordinate()
    outcome = write(
        instance,
        {
            "op": "set",
            "subject": subject,
            "field": "justification",
            "value": "component_not_present",
            "based_on": [target],
        },
    )
    assert outcome.status != "accepted"
    assert outcome.refusal is not None and outcome.refusal.code == code, outcome.refusal
    assert instance.accepted_coordinate() == before


def test_a_revision_73_instance_refuses_based_on_until_it_upgrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.compiler.compiler import COMPILER_REVISION_73

    with monkeypatch.context() as patch:
        patch.setattr(
            "cruxible_core.runtime.instance.current_compiler_coordinate",
            lambda: COMPILER_REVISION_73,
        )
        instance = pair_world(tmp_path)
    assert instance.accepted_coordinate().compiler == COMPILER_REVISION_73
    built = accepted(
        write(
            instance,
            create("c", COMPONENT, "pkg:maven/log4j-core@2.14.1"),
            create("i", INVENTORY, "web"),
            create("o", OCCURRENCE, {"inventory": {"created": "i"}, "component": {"created": "c"}}),
            {"op": "set", "subject": {"created": "o"}, "field": "scope", "value": "required"},
        )
    )
    scope = _claim(built, "scope")
    occurrence = next(
        item.subject
        for item in built.changes
        if item.op == "create" and item.subject and item.subject.startswith(OCCURRENCE)
    )
    before = instance.accepted_coordinate()
    outcome = write(
        instance,
        {
            "op": "set",
            "subject": occurrence,
            "field": "scope",
            "value": "optional",
            "based_on": [scope],
        },
    )
    assert outcome.refusal is not None
    assert outcome.refusal.code == "cruxible.authoring.based_on_requires_compiler_upgrade"
    assert instance.accepted_coordinate() == before


# -- kind/id#field: a field's one live Claim, resolved by the write ---------------


def _exposure(instance: Any, judgment: str) -> str:
    return (
        _read(instance, judgment)
        .statement.subject.artifact_path.removeprefix("subjects/")
        .removesuffix(".json")
    )


def _judge(instance: Any, subject: str, *based_on: str) -> Any:
    return write(
        instance,
        {
            "op": "set",
            "subject": subject,
            "field": "justification",
            "value": "component_not_present",
            "based_on": list(based_on),
        },
    )


@pytest.mark.parametrize("field", ["scope", f"{OCCURRENCE}.scope"])
def test_based_on_names_a_fields_one_live_claim_as_subject_hash_field(
    tmp_path: Path, field: str
) -> None:
    instance, scope, judgment, occurrence = _world(tmp_path)
    accepted(
        write(instance, {"op": "set", "subject": occurrence, "field": "scope", "value": "optional"})
    )
    # Named by the shorthand (short field or predicate, '@' optional) and by id
    # at once: one pin, on the Claim's current version, which clears the row.
    accepted(_judge(instance, _exposure(instance, judgment), f"@{occurrence}#{field}", scope))
    assert _based_on(instance, judgment) == {
        scope: claim_artifact_digest(_read(instance, scope)).tagged
    }
    assert _stale(instance) == []
    _check(instance)


def test_based_on_shorthand_resolves_a_subject_by_its_key(tmp_path: Path) -> None:
    instance = pair_world(tmp_path)
    built = accepted(
        write(
            instance,
            create("c", COMPONENT, "pkg:maven/log4j-core@2.14.1"),
            create("v", VULN, "CVE-2021-44228"),
            create("w", VULN, "CVE-2021-44832"),
            {
                "op": "add",
                "subject": {"created": "c"},
                "field": "affected_by",
                "value": {"created": "v"},
            },
            create("i", INVENTORY, "web"),
            create("o", OCCURRENCE, {"inventory": {"created": "i"}, "component": {"created": "c"}}),
        )
    )
    affected = next(item.claim for item in built.changes if item.op == "add")
    assert affected is not None
    occurrence = next(
        item.subject
        for item in built.changes
        if item.op == "create" and item.subject and item.subject.startswith(OCCURRENCE)
    )
    component = f"{COMPONENT}/pkg:maven/log4j-core@2.14.1"
    outcome = accepted(
        write(
            instance,
            {
                "op": "set",
                "subject": occurrence,
                "field": "scope",
                "value": "required",
                "based_on": [f"{component}#affected_by"],
            },
        )
    )
    scope = _claim(outcome, "scope")
    assert set(_based_on(instance, scope)) == {affected.removeprefix("Claim:")}

    # A second live value: the shorthand no longer names one Claim.
    second = accepted(
        write(
            instance,
            {
                "op": "add",
                "subject": component,
                "field": "affected_by",
                "value": f"{VULN}/CVE-2021-44832",
            },
        )
    )
    other = next(item.claim for item in second.changes if item.op == "add")
    assert other is not None
    before = instance.accepted_coordinate()
    refused = write(
        instance,
        {
            "op": "set",
            "subject": occurrence,
            "field": "scope",
            "value": "optional",
            "based_on": [f"{component}#{AFFECTED_BY}"],
        },
    )
    assert refused.refusal is not None
    assert refused.refusal.code == "cruxible.write.based_on_ambiguous", refused.refusal
    assert set(refused.refusal.candidates) == {
        affected.removeprefix("Claim:"),
        other.removeprefix("Claim:"),
    }
    assert refused.refusal.repair is not None and "by ID" in refused.refusal.repair
    assert instance.accepted_coordinate() == before


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("empty", "cruxible.write.based_on_not_found"),
        ("retired_here", "cruxible.write.based_on_not_found"),
        ("unknown_field", "cruxible.write.unknown_field"),
        ("unknown_subject", "cruxible.write.subject_not_found"),
        ("unknown_kind", "cruxible.write.unknown_kind"),
    ],
)
def test_based_on_shorthand_refuses_rather_than_guessing(
    tmp_path: Path, case: str, code: str
) -> None:
    instance, scope, judgment, occurrence = _world(tmp_path)
    exposure = _exposure(instance, judgment)
    changes: list[dict[str, Any]] = []
    if case == "empty":
        accepted(write(instance, {"op": "retire", "target": scope, "reason": "was-wrong"}))
        named = f"{occurrence}#scope"
    elif case == "retired_here":
        # Retired by this same write: what the write leaves holds no Claim.
        changes.append({"op": "retire", "target": scope, "reason": "was-wrong"})
        named = f"{occurrence}#scope"
    elif case == "unknown_field":
        named = f"{occurrence}#no_such_field"
    elif case == "unknown_subject":
        named = f"{OCCURRENCE}/no-such-occurrence#scope"
    else:
        named = "sec.nothing/x#scope"
    before = instance.accepted_coordinate()
    outcome = write(
        instance,
        *changes,
        {
            "op": "set",
            "subject": exposure,
            "field": "justification",
            "value": "component_not_present",
            "based_on": [named],
        },
    )
    assert outcome.status != "accepted"
    assert outcome.refusal is not None and outcome.refusal.code == code, outcome.refusal
    assert outcome.refusal.field_path is not None
    assert outcome.refusal.field_path.endswith(".based_on")
    assert instance.accepted_coordinate() == before


def test_based_on_shorthand_on_the_slot_written_refuses_as_self(tmp_path: Path) -> None:
    instance, _scope, judgment, _occurrence = _world(tmp_path)
    exposure = _exposure(instance, judgment)
    outcome = _judge(instance, exposure, f"{exposure}#justification")
    assert outcome.refusal is not None
    assert outcome.refusal.code == "cruxible.authoring.based_on_self", outcome.refusal


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        (["@sec.finding/a#kev_status"], ("sec.finding/a#kev_status",)),
        (
            ["Claim:CLM-" + "a" * 32, "sec.finding/CVE#1#x.y", "CLM-" + "a" * 32],
            ("CLM-" + "a" * 32, "sec.finding/CVE#1#x.y"),
        ),
    ],
)
def test_the_write_contract_takes_claim_ids_and_subject_hash_field(
    given: list[str], kept: tuple[str, ...]
) -> None:
    from cruxible_client.contracts.write import SetChange, based_on_slot

    change = SetChange(field="f", value=1, based_on=tuple(given))
    assert change.based_on == kept
    assert based_on_slot("sec.finding/CVE#1#x.y") == ("sec.finding/CVE#1", "x.y")


def test_the_write_contract_takes_a_create_label_hash_field() -> None:
    from cruxible_client.contracts.write import SetChange, based_on_created_slot

    # A label holds no '/', so label#field never reads as kind/id#field.
    change = SetChange(field="f", value=1, based_on=("new-1#x.y", "a#f"))
    assert change.based_on == ("a#f", "new-1#x.y")
    assert based_on_created_slot("new-1#x.y") == ("new-1", "x.y")
    assert based_on_created_slot("ops.item/a#f") is None


@pytest.mark.parametrize(
    "bad", ["CLM-123", "kev_status", "sec.finding/a#", "#kev_status", "Sec/a#f", "A#f", "-a#f"]
)
def test_the_write_contract_refuses_other_based_on_names(bad: str) -> None:
    from pydantic import ValidationError

    from cruxible_client.contracts.write import SetChange

    with pytest.raises(ValidationError, match="kind/id#field or CLM-<12\\+ hex>"):
        SetChange(field="f", value=1, based_on=(bad,))


def _hub_world(tmp_path: Path, count: int) -> tuple[Any, str, str, list[tuple[str, str]]]:
    """One observation hub with ``count`` direct ``based_on`` dependent judgments."""

    from cruxible_core.service.claims.claim_refs import resolve_claim_ref

    instance = pair_world(tmp_path)
    setup_changes: list[dict[str, Any]] = [
        create("c", COMPONENT, "pkg:maven/log4j-core@2.14.1"),
        create("i", INVENTORY, "web"),
        create("o", OCCURRENCE, {"inventory": {"created": "i"}, "component": {"created": "c"}}),
        {"op": "set", "subject": {"created": "o"}, "field": "scope", "value": "required"},
    ]
    for idx in range(count):
        v_ref = f"v{idx}"
        a_ref = f"a{idx}"
        setup_changes.append(create(v_ref, VULN, f"CVE-2026-{idx:05d}"))
        setup_changes.append(
            create(
                a_ref,
                APP_EXPOSURE,
                {"occurrence": {"created": "o"}, "vulnerability": {"created": v_ref}},
            )
        )
    built = accepted(write(instance, *setup_changes))
    scope = _claim(built, "scope")
    occurrence = next(
        item.subject
        for item in built.changes
        if item.op == "create" and item.subject and item.subject.startswith(OCCURRENCE)
    )
    exposures = [
        item.subject
        for item in built.changes
        if item.op == "create" and item.subject and item.subject.startswith(APP_EXPOSURE)
    ]
    assert len(exposures) == count

    dep_outcome = accepted(
        write(
            instance,
            *[
                {
                    "op": "set",
                    "subject": exposure,
                    "field": "justification",
                    "value": "vulnerable_code_not_in_execute_path",
                    "based_on": [scope],
                }
                for exposure in exposures
            ],
        )
    )
    coord = instance.accepted_coordinate()
    scope_full = resolve_claim_ref(instance, coord, scope, require_live=False).claim_id
    dependents: list[tuple[str, str]] = []
    for item in dep_outcome.changes:
        if item.op == "set" and item.field == "justification":
            assert item.subject is not None and item.claim is not None
            full_id = resolve_claim_ref(instance, coord, item.claim, require_live=False).claim_id
            dependents.append((full_id, item.subject))
    assert len(dependents) == count
    return instance, occurrence, scope_full, dependents


def test_unbounded_based_on_stale_tail_past_count_and_byte_caps_with_pagination(
    tmp_path: Path,
) -> None:
    """65 based-on dependents: stale tail behind 55 fresh low-hex IDs surfaces in worker & oracle.

    Also pins that the public dependency-impact read endpoint keeps its
    DependencyImpactBudgetV1(50, 32 KiB) count/byte caps and truncation metadata,
    that ``next`` pagination walks all stale dependents cleanly, and that a
    single-leaf refresh dirties only that one (source, leaf) edge key.
    """

    from unittest.mock import patch

    from cruxible_core.consumers.next import rows as next_rows
    from cruxible_core.coverage.contracts import CoverageAccessProfile
    from cruxible_core.indexes.projection import AcceptedCoordinate
    from cruxible_core.query.impact import (
        DependencyImpactBudgetV1,
        DependencyImpactRequestV1,
        build_dependency_impact,
    )
    from cruxible_core.service.discovery.next import (
        NextRequest,
        _bounded_claim_lineages,
        service_playbill_next,
    )
    from cruxible_core.service.discovery.query import build_accepted_query_facts

    count = 65
    instance, occurrence, scope_full, dependents = _hub_world(tmp_path, count)
    assert _stale(instance) == []
    _check(instance)

    # Revise the hub: all 65 dependents become stale.
    accepted(
        write(instance, {"op": "set", "subject": occurrence, "field": "scope", "value": "optional"})
    )

    # Public dependency-impact endpoint keeps its default (50, 32 KiB) budget and truncation.
    coord = instance.accepted_coordinate()
    query_facts = build_accepted_query_facts(instance, coordinate=coord, include_retired=True)
    current_claims = {row.accepted.path: row.accepted.claim for row in query_facts.claims}
    lineages, _ = _bounded_claim_lineages(instance, coordinate=coord, current_claims=current_claims)
    public_impact = build_dependency_impact(
        DependencyImpactRequestV1(
            at=AcceptedCoordinate.from_internal(coord),
            address=next(
                row.accepted.claim.statement.subject.__class__.claim_statement(row.accepted.path)
                for row in query_facts.claims
                if row.accepted.claim.identity.name == scope_full
            ),
            evaluation_time=AT,
        ),
        facts=query_facts,
        source_lineages=lineages,
        include_retired_sources=True,
    )
    assert public_impact.candidate_dependent_count == count
    assert len(public_impact.dependents) < DependencyImpactBudgetV1().max_dependents
    assert public_impact.coverage.truncated_facets == ("Claim",)
    assert set(public_impact.coverage.reason_codes) == {
        "byte_budget_exceeded",
        "dependent_budget_exceeded",
    }

    # Internal next stale detection surfaces ALL 65 dependents (behind, caught up, and oracle).
    _assert_equivalent(instance, AT)
    stale_all = _stale(instance)
    assert {row.subject_identity for row in stale_all} == {
        f"Claim:{claim_id}" for claim_id, _ in dependents
    }
    _check(instance)

    # Paginate all 65 stale items through service_playbill_next (with other queue items present).
    profile = CoverageAccessProfile(
        profile_id="test", permitted_access_classes=("instance", "public")
    )
    seen_all: list[str] = []
    cursor: str | None = None
    pages = 0
    expected_total: int | None = None
    while True:
        page = service_playbill_next(
            instance,
            request=NextRequest(
                evaluation_time=AT,
                access_profile=profile,
                full_ids=True,
                limit=50,
                cursor=cursor,
            ),
            caller_rung=3,
        )
        if expected_total is None:
            expected_total = page.total_items
            assert expected_total >= count
        else:
            assert page.total_items == expected_total
        seen_all.extend(
            item.subject_identity for item in page.items if item.reason == "claim_dependency_stale"
        )
        pages += 1
        cursor = page.next_cursor
        if cursor is None:
            break
    assert pages >= 2
    assert len(seen_all) == count
    assert set(seen_all) == {f"Claim:{claim_id}" for claim_id, _ in dependents}

    # Refresh the lowest-sorting 55 CLM-... hex IDs so fresh dependents fill >50 items and >32 KiB
    # ahead of the 10 highest-sorting stale tail dependents.
    ordered = sorted(dependents, key=lambda pair: pair[0].encode("utf-8"))
    fresh_prefix = ordered[:55]
    stale_tail = ordered[55:]
    accepted(
        write(
            instance,
            *[
                {
                    "op": "set",
                    "subject": exposure,
                    "field": "justification",
                    "value": "vulnerable_code_not_in_execute_path",
                    "based_on": [scope_full],
                }
                for _, exposure in fresh_prefix
            ],
        )
    )
    _assert_equivalent(instance, AT)
    tail_rows = _stale(instance)
    assert {row.subject_identity for row in tail_rows} == {
        f"Claim:{claim_id}" for claim_id, _ in stale_tail
    }
    _check(instance)

    # Paginate the queue with the 10 tail items.
    seen_tail: list[str] = []
    cursor = None
    tail_pages = 0
    while True:
        page = service_playbill_next(
            instance,
            request=NextRequest(
                evaluation_time=AT,
                access_profile=profile,
                full_ids=True,
                limit=50,
                cursor=cursor,
            ),
            caller_rung=3,
        )
        assert page.total_items >= len(stale_tail)
        seen_tail.extend(
            item.subject_identity for item in page.items if item.reason == "claim_dependency_stale"
        )
        tail_pages += 1
        cursor = page.next_cursor
        if cursor is None:
            break
    assert tail_pages >= 2
    assert len(seen_tail) == len(stale_tail)
    assert set(seen_tail) == {f"Claim:{claim_id}" for claim_id, _ in stale_tail}

    # Refreshing ONE single leaf dirties ONLY that single (source, leaf) SOURCE key.
    leaf_id, leaf_exposure = stale_tail[0]
    accepted(
        write(
            instance,
            {
                "op": "set",
                "subject": leaf_exposure,
                "field": "justification",
                "value": "vulnerable_code_not_in_execute_path",
                "based_on": [scope_full],
            },
        )
    )
    derived_source_keys: list[set[str]] = []
    original_derive = next_rows.derive

    def recording_derive(context: Any, keys: Any, delta: Any) -> None:
        key_set = set(keys)
        derived_source_keys.append({k for fam, k in key_set if fam == next_rows.SOURCE})
        return original_derive(context, key_set, delta)

    with patch.object(next_rows, "derive", recording_derive):
        _drain(instance, AT)
    assert derived_source_keys == [
        {next_rows.source_edge_key(f"Claim:{scope_full}", f"Claim:{leaf_id}")}
    ]
    assert {row.subject_identity for row in _stale(instance)} == {
        f"Claim:{claim_id}" for claim_id, _ in stale_tail[1:]
    }
    _check(instance)


def test_based_on_stale_parity_past_lineage_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A based-on pin older than MAX_DEPENDENCY_LINEAGE_NODES stays stale in worker and oracle."""

    from cruxible_core.service.discovery import next as next_module

    orig_lineages = next_module._bounded_claim_lineages

    def short_lineages(*args: Any, **kwargs: Any) -> Any:
        kwargs["max_nodes"] = 2
        return orig_lineages(*args, **kwargs)

    monkeypatch.setattr(next_module, "_bounded_claim_lineages", short_lineages)

    instance, scope, judgment, occurrence = _world(tmp_path)
    pinned_digest = claim_artifact_digest(_read(instance, scope)).tagged
    _drain(instance, AT)
    assert _stale(instance) == []

    # Revise the hub three times so the pinned v1 digest falls outside the 2-node bounded lineage.
    for value in ("optional", "excluded", "required"):
        accepted(
            write(instance, {"op": "set", "subject": occurrence, "field": "scope", "value": value})
        )
    current_digest = claim_artifact_digest(_read(instance, scope)).tagged
    assert current_digest != pinned_digest

    # Worker (behind and caught up) and oracle fold agree byte for byte.
    _assert_equivalent(instance, AT)
    (row,) = _stale(instance)
    (entry,) = row.detail["stale_inputs"]
    assert entry["pin_role"] == BASED_ON_CLAIM_PIN_ROLE
    assert entry["used_artifact_digest"] == pinned_digest
    assert entry["current_artifact_digest"] == current_digest
    assert entry["lineage_complete"] is False
    _check(instance)


def test_format_21_state_with_truncated_stale_tail_rebuilds_on_upgrade(tmp_path: Path) -> None:
    """An already-caught-up FORMAT 21 state missing a truncated stale tail rebuilds on upgrade."""

    import sqlite3

    from cruxible_core.consumers.next import rows as next_rows
    from cruxible_core.consumers.next.facts import _SCHEMA, _STATE, FORMAT

    assert FORMAT >= 22
    count = 60
    instance, occurrence, scope_full, dependents = _hub_world(tmp_path, count)
    accepted(
        write(instance, {"op": "set", "subject": occurrence, "field": "scope", "value": "optional"})
    )
    assert len(_stale(instance)) == count

    # Rewrite the stored DB into a caught-up FORMAT 21 state that truncated the last 20 dependents
    # under the old single-hub SOURCE key.
    path = _STATE.path(instance)
    current = path.with_suffix(".current")
    path.rename(current)
    prior_schema = _SCHEMA.replace(f"v={FORMAT}", "v=21").replace(
        f"VALUES ({FORMAT})", "VALUES (21)"
    )
    prior = sqlite3.connect(path)
    prior.executescript(prior_schema)
    prior.execute("ATTACH DATABASE ? AS cur", (str(current),))
    tables = [
        str(name)
        for (name,) in prior.execute(
            "SELECT name FROM cur.sqlite_master WHERE type='table' AND name!='format'"
        )
    ]
    for table in tables:
        prior.execute(f"DELETE FROM main.{table}")
        prior.execute(f"INSERT INTO main.{table} SELECT * FROM cur.{table}")
    ordered_deps = sorted(f"Claim:{cid}" for cid, _ in dependents)
    dropped_tail = ordered_deps[40:]
    kept_entries = [
        (str(dep), str(entry))
        for dep, entry in prior.execute(
            "SELECT dependent,entry_json FROM dependency_contributions ORDER BY dependent,ordinal"
        )
        if str(dep) not in set(dropped_tail)
    ]
    prior.execute("DELETE FROM dependency_contributions")
    prior.executemany(
        "INSERT INTO dependency_contributions VALUES (?,?,?,?)",
        [(f"Claim:{scope_full}", dep, 0, entry) for dep, entry in kept_entries],
    )
    prior.execute("DELETE FROM row_keys WHERE family=?", (next_rows.SOURCE,))
    prior.execute(
        "INSERT INTO row_keys VALUES (?,?,NULL,NULL,NULL,NULL)",
        (next_rows.SOURCE, f"Claim:{scope_full}"),
    )
    for dep in dropped_tail:
        prior.execute(
            "DELETE FROM claim_rows WHERE family=? AND key=?", (next_rows.DEPENDENCY, dep)
        )
        prior.execute("DELETE FROM row_keys WHERE family=? AND key=?", (next_rows.DEPENDENCY, dep))
    prior.commit()
    prior.execute("DETACH DATABASE cur")
    prior.close()
    current.unlink()

    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT v FROM format").fetchone() == (21,)
        assert connection.execute(
            "SELECT count(*) FROM claim_rows WHERE family=?", (next_rows.DEPENDENCY,)
        ).fetchone() == (40,)

    # First read refuses the stale FORMAT 21 state (folds instead), then worker rebuilds with no
    # new generation and recovers all 60 stale dependents.
    assert _served(instance, AT) is None
    _assert_equivalent(instance, AT, served=False)
    recovered = _stale(instance)
    assert {row.subject_identity for row in recovered} == set(ordered_deps)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT v FROM format").fetchone() == (FORMAT,)
    _check(instance)
