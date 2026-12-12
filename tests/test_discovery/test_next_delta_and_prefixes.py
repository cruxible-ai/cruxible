"""The two ergonomics that must fail safe: queue deltas and short id prefixes.

Both trade completeness for convenience, so both are only acceptable if the
degenerate case is the SAFE one. A delta against a queue the server no longer
remembers returns the whole queue, never an empty one that reads as "nothing to
do". A prefix that names more than one artifact is refused with the candidates
listed, never resolved to whichever sorted first.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from cruxible_core.authoring.id_prefixes import (
    MINIMUM_PREFIX_HEX,
    AmbiguousIdPrefix,
    resolve_id_prefix,
)

# A and B share their first eight hex characters, which is exactly the shortest
# prefix the resolver will consider; C shares nothing with either.
CLAIM_A = "CLM-" + "abababab" + "ab" * 12
CLAIM_B = "CLM-" + "abababab" + "cd" * 12
CLAIM_C = "CLM-" + "ff" * 16


def test_a_prefix_naming_exactly_one_artifact_resolves_to_its_full_id() -> None:
    resolved = resolve_id_prefix(
        "CLM-ffffffff",
        (CLAIM_A, CLAIM_B, CLAIM_C),
        marker="CLM-",
        label="Claim",
    )

    assert resolved == CLAIM_C


def test_an_ambiguous_prefix_is_refused_with_every_candidate_named() -> None:
    """Refusing blankly would make the caller guess; the candidates are the repair."""
    with pytest.raises(AmbiguousIdPrefix) as raised:
        resolve_id_prefix(
            "CLM-" + "abababab"[:MINIMUM_PREFIX_HEX],
            (CLAIM_A, CLAIM_B, CLAIM_C),
            marker="CLM-",
            label="Claim",
        )

    message = str(raised.value)
    assert AmbiguousIdPrefix.error_code in message
    assert CLAIM_A in message
    assert CLAIM_B in message
    assert CLAIM_C not in message


def test_a_full_id_passes_through_untouched_even_when_it_is_also_a_prefix() -> None:
    """A caller who pasted the whole id must not be re-interpreted."""
    assert resolve_id_prefix(CLAIM_A, (CLAIM_A, CLAIM_B), marker="CLM-", label="Claim") == CLAIM_A


def test_a_full_id_that_matches_nothing_is_returned_for_the_caller_to_refuse() -> None:
    """Resolution is not a lookup: not-found stays the caller's own refusal."""
    assert resolve_id_prefix(CLAIM_C, (CLAIM_A,), marker="CLM-", label="Claim") == CLAIM_C


@pytest.mark.parametrize(
    "value",
    [
        "CLM-abc",  # shorter than the minimum
        "CLM-abcdefgh",  # not hex
        "PRP-abcdefff",  # a different marker
        "abcdefff",  # no marker at all
    ],
)
def test_only_a_well_formed_short_prefix_resolves(value: str) -> None:
    assert resolve_id_prefix(value, (CLAIM_A, CLAIM_B), marker="CLM-", label="Claim") == value


def _result(item_ids: tuple[str, ...], *, digest_hex: str = "9"):  # type: ignore[no-untyped-def]
    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_core.service.discovery.next import (
        PlaybillNextHealthV1,
        PlaybillNextItemV1,
        PlaybillNextRepairV1,
        PlaybillNextResultV2,
        PlaybillNextStatusV1,
        playbill_next_item_id,
    )

    items = []
    for item_id in item_ids:
        item = PlaybillNextItemV1.model_construct(
            item_id="",
            severity="warning",
            domain="accepted_state",
            reason="claim_conflicted",
            subject_identity=f"Claim:{item_id}",
            related_identities=(),
            detail={},
            repair=PlaybillNextRepairV1(
                operation="cruxible.authoring.example",
                target=f"Claim:{item_id}",
                required_change="restate",
                arguments={},
            ),
        )
        items.append(item.model_copy(update={"item_id": playbill_next_item_id(item)}))
    return PlaybillNextResultV2.model_construct(
        coordinate=AcceptedCoordinate(
            git_oid="1" * 64,
            semantic_root="sha256:" + "2" * 64,
            generation_root="sha256:" + "3" * 64,
            compiler_digest="sha256:" + "4" * 64,
        ),
        evaluation_time=datetime(2026, 8, 20, tzinfo=UTC),
        observed_domains=(
            "accepted_state",
            "workspace_floor",
            "workspace_sources",
            "workspace_projections",
        ),
        unobserved_domains=(),
        status=PlaybillNextStatusV1(
            blocking=False,
            instance=PlaybillNextHealthV1(state="active"),
            floor=PlaybillNextHealthV1(state="current"),
            ledger_mirror=PlaybillNextHealthV1(state="not_configured"),
            provider_lane=PlaybillNextHealthV1(state="not_reported"),
            procedure_catalog=PlaybillNextHealthV1(state="not_observed"),
            compiler=PlaybillNextHealthV1(state="current"),
            line_dispatch=PlaybillNextHealthV1(state="idle"),
            consumers=PlaybillNextHealthV1(state="current"),
            triggers=PlaybillNextHealthV1(state="scheduled"),
        ),
        items=tuple(items),
        total_items=len(items),
        result_digest="sha256:" + digest_hex * 64,
        attestation_head_digest="sha256:" + "7" * 64,
    )


def _v2_result(item_ids: tuple[str, ...]):  # type: ignore[no-untyped-def]
    from cruxible_core.service.discovery.next import (
        PlaybillNextResultV2,
        playbill_next_result_digest,
    )

    base = _result(item_ids)
    values = {
        name: getattr(base, name)
        for name in type(base).model_fields
        if name not in {"tag", "result_digest"}
    }
    provisional = PlaybillNextResultV2.model_construct(
        **values,
        result_digest="sha256:" + "0" * 64,
    )
    return provisional.model_copy(
        update={"result_digest": playbill_next_result_digest(provisional)}
    )


def test_a_delta_against_an_unknown_digest_returns_the_whole_queue() -> None:
    """The server forgot; the safe answer is everything, not nothing."""
    from cruxible_core.service.discovery.next import _delta_of

    full = _result(("one", "two"))

    delta = _delta_of(full, since="sha256:" + "0" * 64, scope="test")

    assert delta is full
    assert len(delta.items) == 2
    assert delta.delta_since is None


def test_a_delta_against_a_known_digest_carries_additions_and_removals() -> None:
    from cruxible_core.service.discovery.next import (
        _delta_of,
        _remember_queue,
    )

    first = _result(("one", "removed"), digest_hex="8")
    _remember_queue(first.result_digest, first.items, scope="test")
    second = _result(("one", "two"), digest_hex="9")

    delta = _delta_of(second, since=first.result_digest, scope="test")

    assert {item.subject_identity for item in delta.items} == {"Claim:two"}
    removed_id = next(
        item.item_id for item in first.items if item.subject_identity == "Claim:removed"
    )
    assert delta.removed_item_ids == (removed_id,)
    assert delta.delta_since == first.result_digest
    assert delta.result_digest == second.result_digest

    _remember_queue(second.result_digest, second.items, scope="test")
    unchanged = _delta_of(second, since=delta.result_digest, scope="test")
    assert unchanged.items == ()
    assert unchanged.result_digest == second.result_digest
    assert unchanged.delta_since == second.result_digest

    repeated = _delta_of(second, since=first.result_digest, scope="test")
    assert repeated.model_dump_json() == delta.model_dump_json()


def test_v2_delta_reuses_the_real_whole_queue_cursor_without_memo_collision() -> None:
    from cruxible_core.service.discovery.next import (
        PlaybillNextResultV2,
        _delta_of,
        _remember_queue,
    )

    first = _v2_result(("one", "removed"))
    second = _v2_result(("one", "two"))
    assert first.result_digest != second.result_digest
    _remember_queue(first.result_digest, first.items, scope="test")
    _remember_queue(second.result_digest, second.items, scope="test")

    first_delta = _delta_of(second, since=first.result_digest, scope="test")
    repeated_delta = _delta_of(second, since=first.result_digest, scope="test")
    unchanged = _delta_of(second, since=second.result_digest, scope="test")

    assert first_delta.model_dump_json() == repeated_delta.model_dump_json()
    assert first_delta.result_digest == second.result_digest
    assert first_delta.delta_since == first.result_digest
    removed_ids = tuple(
        item.item_id for item in first.items if item.subject_identity == "Claim:removed"
    )
    assert first_delta.removed_item_ids == removed_ids
    # Removed items are excluded from items[] on next --delta (reported only in removed_item_ids).
    assert not (set(removed_ids) & {item.item_id for item in first_delta.items})
    assert [item.subject_identity for item in first_delta.items] == ["Claim:two"]
    assert unchanged.items == ()
    assert unchanged.result_digest == second.result_digest
    assert unchanged.removed_item_ids == ()
    assert PlaybillNextResultV2.model_validate_json(first_delta.model_dump_json()) == first_delta


def test_v2_delta_reports_every_removal_in_ascii_order() -> None:
    from cruxible_core.service.discovery.next import _delta_of, _remember_queue

    first = _v2_result(("kept", "removed-z", "removed-a", "removed-m"))
    second = _v2_result(("kept",))
    _remember_queue(first.result_digest, first.items, scope="test")

    delta = _delta_of(second, since=first.result_digest, scope="test")
    expected = tuple(
        sorted(
            (item.item_id for item in first.items if item.subject_identity != "Claim:kept"),
            key=lambda value: value.encode("ascii"),
        )
    )

    assert len(expected) == 3
    assert delta.removed_item_ids == expected
    assert delta.items == ()
    assert len(delta.removed_item_ids) == len(set(delta.removed_item_ids))


def test_v2_removed_item_ids_are_presentation_only_and_shape_checked() -> None:
    from pydantic import ValidationError

    from cruxible_client import contracts
    from cruxible_core.service.discovery.next import (
        PlaybillNextResultV2,
        playbill_next_result_digest,
    )

    base = _result(("added",))
    item_id = base.items[0].item_id
    removed_id = "sha256:" + "f" * 64
    values = {
        name: getattr(base, name)
        for name in type(base).model_fields
        if name not in {"tag", "result_digest"}
    }
    delta = PlaybillNextResultV2.model_validate(
        {
            **values,
            "result_digest": "sha256:" + "9" * 64,
            "attestation_head_digest": "sha256:" + "7" * 64,
            "delta_since": "sha256:" + "8" * 64,
            "removed_item_ids": [removed_id],
        }
    )

    assert "removed_item_ids" in delta.model_dump(mode="json")
    invalid_full = delta.model_copy(update={"delta_since": None})
    invalid_full = invalid_full.model_copy(
        update={"result_digest": playbill_next_result_digest(invalid_full)}
    )
    with pytest.raises(ValidationError, match="only on a delta"):
        PlaybillNextResultV2.model_validate(invalid_full.model_dump(mode="json"))
    with pytest.raises(ValidationError, match="must not appear in carried"):
        PlaybillNextResultV2.model_validate(
            delta.model_dump(mode="json") | {"removed_item_ids": [item_id]}
        )

    reversed_ids = ["sha256:" + "f" * 64, "sha256:" + "e" * 64]
    with pytest.raises(ValidationError, match="ASCII byte-sorted and unique"):
        PlaybillNextResultV2.model_validate(
            delta.model_dump(mode="json") | {"removed_item_ids": reversed_ids, "items": []}
        )
    with pytest.raises(ValidationError, match="ASCII byte-sorted and unique"):
        PlaybillNextResultV2.model_validate(
            delta.model_dump(mode="json") | {"removed_item_ids": [removed_id, removed_id]}
        )

    without_removed = delta.model_copy(update={"removed_item_ids": ()})
    assert playbill_next_result_digest(delta) == playbill_next_result_digest(without_removed)

    full = _v2_result(("one",))
    internal_dump = full.model_dump(mode="json")
    assert "removed_item_ids" not in internal_dump
    public = contracts.NextResult.model_validate(internal_dump)
    assert "removed_item_ids" not in public.model_dump(mode="json")


@pytest.mark.parametrize(
    ("operation", "arguments", "forbidden"),
    [
        ("cruxible.claim.retire", {"claim_id": "CLM-" + "1" * 32}, "REQUEST_FILE"),
        ("cruxible.authoring.example", {}, "PAYLOAD_FILE"),
        ("cruxible.authoring.bind", {}, "PAYLOAD_FILE"),
        ("cruxible.files.propose", {}, "BUNDLE_FILE"),
    ],
)
def test_a_repair_command_never_carries_an_unfilled_file_placeholder(
    operation: str,
    arguments: dict[str, str],
    forbidden: str,
) -> None:
    """`command` is advertised as runnable, so it must not contain a fake path."""
    from cruxible_core.service.discovery.next import _repair_command

    command = _repair_command(operation, arguments=arguments)  # type: ignore[arg-type]

    assert forbidden not in command
    assert command.startswith("cruxible ")


def test_a_retire_repair_names_the_retire_verb_on_every_surface() -> None:
    """The dedicated retire route is gone; a retire repair names the write verb."""
    from cruxible_core.service.discovery.next import _REPAIR_TOOLS, _repair_command

    claim = "CLM-" + "1" * 32
    arguments = {"claim_id": claim}
    assert _REPAIR_TOOLS["cruxible.claim.retire"] == "cruxible_retire"
    assert _repair_command("cruxible.claim.retire", arguments=arguments) == (
        f"cruxible retire {claim}"
    )
    assert _repair_command("cruxible.claim.retire", arguments=arguments, surface="mcp") == (
        f'cruxible_retire(target="{claim}")'
    )
    assert _repair_command("cruxible.claim.retire", arguments=arguments, surface="sdk") == (
        f'cx.retire("{claim}")'
    )


def test_restating_and_contest_repairs_run_on_the_default_profile_on_every_surface() -> None:
    """R07: a repair whose authoring door moved to `full` is a set or write call instead."""
    from cruxible_core.mcp.curation import _DEFAULT_TOOLS
    from cruxible_core.service.discovery.next import _REPAIR_TOOLS, _repair_command

    assert _REPAIR_TOOLS["cruxible.set"] in _DEFAULT_TOOLS
    assert _REPAIR_TOOLS["cruxible.write"] in _DEFAULT_TOOLS
    claim = "CLM-" + "1" * 32
    capture = "sha256:" + "2" * 64
    restate = {
        "claim_id": claim,
        "subject": "dev.item/tidy-cli",
        "field": "dev.item.status",
        "value": "done",
        "role": "observation",
        "capture_digest": capture,
    }
    assert _repair_command("cruxible.set", arguments=restate) == (
        "cruxible set dev.item/tidy-cli dev.item.status done "
        f"--role observation --capture {capture}"
    )
    assert _repair_command("cruxible.set", arguments=restate, surface="mcp") == (
        'cruxible_set(subject="dev.item/tidy-cli", field="dev.item.status", '
        'value="done", role="observation", '
        f'evidence={{"kind": "capture", "capture": "{capture}"}})'
    )
    assert _repair_command("cruxible.set", arguments=restate, surface="sdk") == (
        'cx.set("dev.item/tidy-cli", "dev.item.status", "done", role="observation", '
        f'evidence={{"kind": "capture", "capture": "{capture}"}})'
    )
    one = {"claim_ids": [claim, "CLM-" + "3" * 32], "changes": [{"op": "retire", "target": claim}]}
    assert _repair_command("cruxible.write", arguments=one) == f"cruxible retire {claim}"
    assert _repair_command("cruxible.write", arguments=one, surface="mcp") == (
        f'cruxible_write(changes=[{{"op": "retire", "target": "{claim}"}}])'
    )
    assert _repair_command("cruxible.write", arguments=one, surface="sdk") == (
        f'cx.retire("{claim}")'
    )


def test_a_repair_command_fills_the_placeholder_when_the_row_names_the_file() -> None:
    from cruxible_core.service.discovery.next import _repair_command

    command = _repair_command(
        "cruxible.authoring.bind",
        arguments={"payload_file": "/" + "tmp/bind payload.json"},
    )

    assert command == ("cruxible authoring bind --payload-file '/" + "tmp/bind payload.json'")


def test_dropping_a_placeholder_drops_the_flag_that_introduced_it() -> None:
    """A dangling `--payload-file` with no operand is worse than neither."""
    from cruxible_core.service.discovery.next import _repair_command

    assert _repair_command("cruxible.authoring.bind", arguments={}) == ("cruxible authoring bind")
