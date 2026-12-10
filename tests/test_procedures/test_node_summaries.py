"""Node run summaries: built from in-memory counters, typed by kind, bounded in bytes."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, get_args

import pytest

from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.claim_evidence import (
    ClaimsDiagnostic,
    CompleteWhenResult,
    FindingKind,
)
from cruxible_client.contracts.procedures.node_summary import (
    NODE_RUN_SUMMARY_ADAPTER,
    NODE_SUMMARY_CAPTURE_DIGESTS_MAX,
    NODE_SUMMARY_GUARD_OPERANDS_MAX,
    NODE_SUMMARY_INT_MAX,
    NODE_SUMMARY_MAX_BYTES,
    NODE_SUMMARY_TEXT_MAX,
    CallRunSummary,
    ClaimsRunSummary,
    EgressRunSummary,
    ExtractRunSummary,
    GuardOperand,
    GuardRunSummary,
    ReadRunSummary,
    ReobservationRefusalReason,
    RepeatRunSummary,
    RunCounts,
    TransformRunSummary,
    run_counts,
)
from cruxible_client.contracts.shapes import DuplicateArm
from cruxible_core.cli.commands.playbill import _run_node_line
from cruxible_core.procedures.claims_changes import (
    CoreClaimChange,
    CoreReobservationChange,
    CoreRetirementChange,
    CoreSubjectChange,
)
from cruxible_core.procedures.claims_diagnostics import ClaimsDiagnostics
from cruxible_core.procedures.node_summaries import (
    call_summary,
    claims_delivery,
    claims_summary,
    extract_summary,
    guard_summary,
    halt_summary,
    record_summary,
    row_count,
    transform_summary,
)
from cruxible_core.service.procedures.procedure_runs import run_node

DIGEST = "sha256:" + "a" * 64


def _claim(kind: str = "literal", predecessor: str | None = None) -> Any:
    return CoreClaimChange.model_construct(
        statement=SimpleNamespace(object=SimpleNamespace(kind=kind)), predecessor=predecessor
    )


def _diagnostics(kinds: dict[FindingKind, int], same: int = 0) -> ClaimsDiagnostics:
    diagnostics = ClaimsDiagnostics()
    for kind, count in kinds.items():
        for _ in range(count):
            diagnostics.add(ClaimsDiagnostic.model_construct(kind=kind, target="t"))
    diagnostics.same = same
    return diagnostics


def test_claims_summary_counts_each_change_once() -> None:
    changes = [
        _claim(),
        _claim(),
        _claim(predecessor="c1"),
        _claim(kind="none"),
        _claim(kind="none", predecessor="c2"),
        CoreSubjectChange.model_construct(),
        CoreReobservationChange.model_construct(),
        CoreRetirementChange.model_construct(),
        CoreRetirementChange.model_construct(),
    ]
    summary = claims_summary(
        changes,
        _diagnostics(
            {"claim_not_in_source": 3, "incomplete_source": 2, "held_disagrees": 1}, same=4
        ),
        downgraded=1,
        delivery="settled",
    )
    assert summary == ClaimsRunSummary(
        written=2,
        revised=1,
        inverse_written=2,
        subjects_created=1,
        re_observed=1,
        no_op=3,
        retired=2,
        surfaced=3,
        downgraded=1,
        skipped={"held_disagrees": 1, "incomplete_source": 1},
        delivery="settled",
    )


def test_a_refused_reobservation_is_counted_by_reason_not_as_re_observed() -> None:
    changes = [CoreReobservationChange.model_construct() for _ in range(3)]
    summary = claims_summary(
        changes,
        _diagnostics({}, same=4),
        downgraded=0,
        delivery="unchanged",
        reobservations_refused={"claim_not_live": 1, "head_moved": 1, "content_not_cited": 0},
    )
    assert summary.re_observed == 1
    assert summary.reobservations_refused == {"claim_not_live": 1, "head_moved": 1}
    assert summary.no_op == 1
    # Still unchanged items: the run's unchanged count keeps them.
    assert run_counts([summary]).unchanged == 4
    # A summary without refusals keeps its recorded shape.
    assert "reobservations_refused" not in claims_summary(
        changes, _diagnostics({}, same=3), downgraded=0, delivery="unchanged"
    ).model_dump(mode="json")


def test_claims_delivery_reads_the_receipt_kind() -> None:
    def receipt(tag: str, **fields: object) -> object:
        return SimpleNamespace(tag=f"playbill-terminal-egress-{tag}", **fields)

    assert claims_delivery(receipt("receipt-v4", outcome="settled")) == "settled"
    assert claims_delivery(receipt("receipt-v4", outcome="proposed")) == "proposed"
    assert claims_delivery(receipt("receipt-v3")) == "proposed"
    assert claims_delivery(receipt("unchanged-receipt-v1")) == "unchanged"
    assert claims_delivery(receipt("still-current-receipt-v1")) == "still_current"
    # Anything else is still a delivery, never a failure.
    assert claims_delivery(receipt("receipt-v2", disposition="received")) == "delivered"
    assert claims_delivery(object()) == "delivered"


def test_guard_summary_keeps_numeric_and_bool_operands_only() -> None:
    trace = {
        "all": [
            {"left": 3, "operator": "gt", "right": 1},
            {"left": "secret", "operator": "eq", "right": "value"},
            {"left": "kev", "operator": "in", "right": ["kev", "epss"]},
            {"not": {"operator": "present", "ref": "$steps.x", "present": True}},
            {"any": [{"left": True, "operator": "eq", "right": "yes"}]},
        ]
    }
    summary = guard_summary(False, trace)
    assert summary.branch == "else"
    assert summary.operands == (
        GuardOperand(operator="gt", left=3, right=1),
        GuardOperand(operator="present", left=True),
        GuardOperand(operator="eq", left=True),
    )
    assert "secret" not in summary.model_dump_json() and "kev" not in summary.model_dump_json()
    wide = guard_summary(
        True, {"any": [{"left": n, "operator": "eq", "right": n} for n in range(11)]}
    )
    assert len(wide.operands) == NODE_SUMMARY_GUARD_OPERANDS_MAX
    assert wide.operands_truncated == 11 - NODE_SUMMARY_GUARD_OPERANDS_MAX


def test_counts_of_records_rows_and_captures() -> None:
    assert row_count([1, 2]) == 2
    assert row_count({"records": [1], "rows": [1], "count": 1}) == 1
    assert row_count({"rows": [1, 2, 3]}) == 3
    assert row_count({"value": {}, "result": 4}) is None
    shaped = transform_summary("join", [2, 1], {"records": [1, 2]})
    assert (shaped.rows_in, shaped.rows_out) == (3, 2)
    aggregated = transform_summary("aggregate", [2], {"value": {}, "result": 2})
    assert (aggregated.rows_in, aggregated.rows_out) == (2, None)
    assert transform_summary("derive", [], {"value": {}}).rows_in is None
    many = {f"f{n}": f"sha256:{n:064x}" for n in range(10)}
    call = call_summary(many, {**many, "other": "sha256:" + "b" * 64})
    assert call.captures == 10 and len(call.capture_digests) == NODE_SUMMARY_CAPTURE_DIGESTS_MAX
    assert call_summary(("capture",), None) == CallRunSummary(captures=0)
    # A capture field holding something other than a digest is not a Capture.
    assert call_summary(("capture",), {"capture": "x" * 5000}) == CallRunSummary(captures=0)


#: The widest legal text a summary could meet: 512 four-byte code points, plus
#: control characters, which canonical JSON escapes to six bytes each.
WIDE_TEXT = "/" + "\U0001f600" * 255 + "\u0001" * 256
HUGE = 10**3000


def _worst_cases() -> list[Any]:
    """Each kind at its bound, built through the same builders the executor uses."""

    kinds = get_args(FindingKind)
    big = NODE_SUMMARY_INT_MAX
    extract = SimpleNamespace(
        held=[DuplicateArm.model_construct()] * 3,
        invalid_records=HUGE,
        invalid_fields={"a": HUGE, "b": HUGE},
        complete=False,
        complete_when_result=CompleteWhenResult.model_construct(
            count_at=WIDE_TEXT, expected=HUGE, observed=-HUGE, held=False
        ),
    )
    many = {f"f{n}": DIGEST for n in range(100)}
    return [
        extract_summary(extract),  # type: ignore[arg-type]
        transform_summary("aggregate", [HUGE, HUGE], {"records": [1]}),
        ReadRunSummary(rows=big),
        call_summary(many, many),
        guard_summary(
            False,
            {"any": [{"left": -HUGE, "operator": "not_in", "right": HUGE} for _ in range(20)]},
        ),
        guard_summary(
            True,
            {"all": [{"left": -big, "operator": "ge", "right": big} for _ in range(20)]},
        ),
        claims_summary(
            [],
            SimpleNamespace(counts=dict.fromkeys(kinds, HUGE), same=HUGE),  # type: ignore[arg-type]
            downgraded=HUGE,
            delivery="still_current",
            reobservations_refused=dict.fromkeys(get_args(ReobservationRefusalReason), HUGE),
        ),
        EgressRunSummary(kind="post_inbox", emitted=big, unposted=big),
        halt_summary(WIDE_TEXT),
        RepeatRunSummary(attempts=big),
    ]


@pytest.mark.parametrize("summary", _worst_cases(), ids=lambda s: s.kind)
def test_every_summary_kind_is_bounded_and_round_trips(summary: Any) -> None:
    wire = summary.model_dump(mode="json")
    assert len(canonical_bytes(wire)) <= NODE_SUMMARY_MAX_BYTES
    assert NODE_RUN_SUMMARY_ADAPTER.validate_python(wire) == summary


def test_oversized_source_values_are_left_out_and_marked() -> None:
    extract, *_, guard, _, _, _, halt, _ = _worst_cases()
    check = extract.complete_when
    assert check.count_at == WIDE_TEXT[:NODE_SUMMARY_TEXT_MAX] and check.count_at_truncated
    assert check.expected is None and check.observed is None and check.out_of_range
    assert extract.invalid_records == NODE_SUMMARY_INT_MAX
    (first, *_) = guard.operands
    assert first == GuardOperand(operator="not_in", out_of_range=True)
    assert guard.operands_truncated == 20 - NODE_SUMMARY_GUARD_OPERANDS_MAX
    assert halt.reason_truncated and len(halt.reason) == NODE_SUMMARY_TEXT_MAX


def test_the_contract_refuses_unbounded_scalars() -> None:
    from pydantic import ValidationError

    for bad in (
        {"kind": "read", "rows": NODE_SUMMARY_INT_MAX + 1},
        {"kind": "call", "captures": 1, "capture_digests": ["not-a-digest"]},
        {"kind": "transform", "transform_kind": "x" * 100},
        {"kind": "guard", "branch": "then", "operands": [{"operator": "x" * 100}]},
        {"kind": "guard", "branch": "then", "operands": [{"operator": "gt", "left": HUGE}]},
        {"kind": "halt", "reason": "r" * (NODE_SUMMARY_TEXT_MAX + 1)},
    ):
        with pytest.raises(ValidationError):
            NODE_RUN_SUMMARY_ADAPTER.validate_python(bad)


def test_a_summary_that_cannot_be_built_is_left_out_not_raised() -> None:
    summaries: dict[str, Any] = {"n": ReadRunSummary(rows=1)}

    def broken() -> Any:
        return ReadRunSummary(rows=-1)

    record_summary(summaries, "n", broken)
    assert summaries == {}


def test_run_node_reads_a_payload_with_or_without_a_summary() -> None:
    old = run_node({"node_id": "n", "kind": "project", "verdict": "succeeded"}, sequence=3)
    assert old.summary is None and old.node == "n"
    read = run_node(
        {
            "node_id": "w",
            "kind": "read",
            "verdict": "succeeded",
            "summary": {"kind": "read", "rows": 4},
        },
        sequence=4,
    )
    assert read.summary == ReadRunSummary(rows=4)


@pytest.mark.parametrize(
    ("summary", "line"),
    [
        (
            ExtractRunSummary(
                records=1247,
                invalid_records=1,
                duplicates=0,
                invalid_fields=2,
                complete=False,
                complete_when={
                    "count_at": "/count",
                    "expected": 1247,
                    "observed": 1247,
                    "held": True,
                },
            ),
            "entries extract succeeded: 1247 records, 1 invalid record, 2 invalid fields, "
            "complete_when 1247/1247, incomplete",
        ),
        (
            TransformRunSummary(transform_kind="filter", rows_in=1247, rows_out=12),
            "entries transform succeeded: filter 1247 -> 12 rows",
        ),
        (
            GuardRunSummary(
                branch="then", operands=(GuardOperand(operator="gt", left=12, right=0),)
            ),
            "entries guard succeeded: took then (12 gt 0)",
        ),
        (
            ClaimsRunSummary(
                written=3,
                revised=0,
                inverse_written=0,
                subjects_created=0,
                re_observed=9,
                no_op=0,
                retired=0,
                surfaced=0,
                downgraded=0,
                skipped={"extract_refused": 1},
                delivery="proposed",
            ),
            "entries claims succeeded: 3 written, 9 re-observed, skipped extract_refused=1; "
            "proposed",
        ),
        (
            ClaimsRunSummary(
                written=0,
                revised=0,
                inverse_written=0,
                subjects_created=0,
                re_observed=7,
                reobservations_refused={"claim_not_live": 2},
                no_op=0,
                retired=0,
                surfaced=0,
                downgraded=0,
                delivery="unchanged",
            ),
            "entries claims succeeded: 7 re-observed, re-observation not recorded "
            "claim_not_live=2; unchanged",
        ),
    ],
)
def test_cli_prints_one_compact_line_per_node(summary: Any, line: str) -> None:
    node = {
        "node": "entries",
        "kind": summary.kind,
        "verdict": "succeeded",
        "summary": summary.model_dump(mode="json"),
    }
    assert _run_node_line(node) == line


def test_run_detail_prints_a_node_line_per_finished_node(capsys: Any) -> None:
    from cruxible_client.contracts.operational_reads import GetRunNode
    from cruxible_core.cli.commands.playbill import _echo_source_observations

    nodes = [
        GetRunNode(
            node="watched",
            kind="read",
            verdict="succeeded",
            sequence=2,
            summary=ReadRunSummary(rows=12),
        ),
        GetRunNode(node="tidy", kind="project", verdict="succeeded", sequence=3),
    ]
    state = SimpleNamespace(source_observations=[], terminal_egress=[], nodes=nodes)
    _echo_source_observations(state)  # type: ignore[arg-type]
    assert capsys.readouterr().out == (
        "Node watched read succeeded: 12 rows\nNode tidy project succeeded\n"
    )


@pytest.mark.parametrize("size", [5, 200])
def test_transform_rows_are_counted_from_the_inputs_the_transform_resolved(
    tmp_path: Any, monkeypatch: Any, size: int
) -> None:
    """The summary reads each input's length once: no second resolution, no record walk."""

    from cruxible_core.procedures import execution
    from tests.test_procedures.test_closed_transforms import _feed, _returned, _run, _status
    from tests.test_procedures.test_closed_transforms import _transform as transform

    resolved: list[tuple[str, object]] = []
    counted: list[object] = []
    summaries: list[Any] = []
    real_resolve, real_count, real_summary = (
        execution._resolve_node_template,
        execution.row_count,
        execution.transform_summary,
    )

    def resolve(reference: object, **kwargs: Any) -> object:
        value = real_resolve(reference, **kwargs)
        resolved.append((kwargs["node_id"], value))
        return value

    def count(value: object) -> int | None:
        counted.append(value)
        return real_count(value)

    def summary(*args: Any) -> Any:
        summaries.append(found := real_summary(*args))
        return found

    monkeypatch.setattr(execution, "_resolve_node_template", resolve)
    monkeypatch.setattr(execution, "row_count", count)
    monkeypatch.setattr(execution, "transform_summary", summary)
    records = tuple(_status("open") for _ in range(size))
    nodes = (
        _feed(*records),
        transform(
            "kept",
            "filter",
            {
                "input": "$steps.feed.rows",
                "where": {"op": "present", "of": {"$ref": "item", "path": ["fields", "status"]}},
            },
        ),
        _returned("kept"),
    )
    result, _sinks = _run(nodes, tmp_path)
    assert result.status == "succeeded", result
    (filtered,) = summaries
    assert (filtered.rows_in, filtered.rows_out) == (size, size)
    # The filter resolved its one input once, and the summary counted that very value.
    kept = [value for node_id, value in resolved if node_id == "kept"]
    assert len(kept) == 1
    assert any(value is kept[0] for value in counted)
    # Constant work whatever the size: the filter's and the result's one resolution
    # each, and one length read for the summary.
    assert len(resolved) == 2 and len(counted) == 1


class _V1ClaimsSink:
    """A sink that is no preparer: it could only receive an unprepared v1 claims request."""

    def __init__(self) -> None:
        self.requests: list[Any] = []

    def deliver_terminal_egress(self, *, request: Any) -> Any:
        self.requests.append(request)
        raise AssertionError("an unprepared claims request is never delivered")


def test_an_unprepared_claims_terminal_is_refused_before_delivery(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """A claims terminal is delivered prepared (v2, or its prepared no-op) or not at all.

    A sink that cannot prepare is never handed a v1 claims request: the terminal
    is refused before delivery, and the served run state reads that refusal back.
    """

    from cruxible_core.exhaust.payloads import read_payload
    from cruxible_core.service.procedures import procedure_runs
    from cruxible_core.storage.cas import BodyAccessContext
    from tests.test_pilot.support import pilot_world
    from tests.test_procedures.test_claims_terminal import run

    sink = _V1ClaimsSink()
    results: list[Any] = []
    real = procedure_runs.service_execute_direct_procedure

    def execute(*args: Any, **kwargs: Any) -> Any:
        results.append(found := real(*args, **{**kwargs, "egress_sink": sink}))
        return found

    monkeypatch.setattr(procedure_runs, "service_execute_direct_procedure", execute)
    instance, root = pilot_world(tmp_path, "kev.json")
    state = run(instance, root)
    assert sink.requests == []
    (result,) = results
    assert result.status == "refused", result
    assert result.refusal is not None and result.refusal.code == "proposal_item_invalid"
    assert state.status == "node_refused", state
    access = BodyAccessContext(principal_id="test", can_read_body=True)
    egress = [
        read_payload(instance.body_store(), stored.record.payload_digest, access=access)
        for stored in procedure_runs._records_for_run(instance, result.run_id)
        if stored.record.event_kind == "terminal_egress"
    ]
    assert [payload["verdict"] for payload in egress] == ["refused"]
    assert egress[0]["refusal_code"] == "proposal_item_invalid"


def test_a_negative_source_expectation_keeps_the_extract_summary() -> None:
    """A source may state any count, -1 too: the summary keeps it, and the check failed."""

    check = CompleteWhenResult(count_at="/count", expected=-1, observed=3, held=False)
    outcome = SimpleNamespace(
        held=[], invalid_records=0, invalid_fields={}, complete=False, complete_when_result=check
    )
    summaries: dict[str, Any] = {}
    record_summary(summaries, "entries", lambda: extract_summary(outcome))  # type: ignore[arg-type]
    summary = summaries["entries"]
    assert summary.complete_when.expected == -1 and summary.complete_when.observed == 3
    assert not summary.complete_when.held and not summary.complete_when.out_of_range


class _CountingInputs(tuple):  # type: ignore[type-arg]
    """A transform's record inputs that count how many of them the summary looks at."""

    seen = 0

    def __iter__(self) -> Any:
        for item in super().__iter__():
            type(self).seen += 1
            yield item


@pytest.mark.parametrize("fan_in", [4, 64])
def test_union_fan_in_is_matched_in_constant_time_per_input(
    tmp_path: Any, monkeypatch: Any, fan_in: int
) -> None:
    from cruxible_core.procedures import execution
    from tests.test_procedures.test_closed_transforms import _returned, _run, _status
    from tests.test_procedures.test_closed_transforms import _transform as transform

    real_inputs = execution._record_inputs
    _CountingInputs.seen = 0
    monkeypatch.setattr(
        execution, "_record_inputs", lambda spec: _CountingInputs(real_inputs(spec))
    )
    summaries: list[Any] = []
    real_summary = execution.transform_summary

    def summary(*args: Any) -> Any:
        summaries.append(found := real_summary(*args))
        return found

    monkeypatch.setattr(execution, "transform_summary", summary)
    from cruxible_client.contracts.procedures.models import ProjectNode

    # Distinct authored inputs: one feed per input, so no two references are one object.
    feeds = tuple(
        ProjectNode(
            node_id=f"feed{n}",
            literal={"rows": {"records": [_status("open"), _status("closed")], "complete": True}},
            as_=f"feed{n}",
        )
        for n in range(fan_in)
    )
    nodes = (
        *feeds,
        transform("merged", "union", {"inputs": [f"$steps.feed{n}.rows" for n in range(fan_in)]}),
        _returned("merged"),
    )
    result, _sinks = _run(nodes, tmp_path)
    assert result.status == "succeeded", result
    (merged,) = summaries
    assert (merged.rows_in, merged.rows_out) == (2 * fan_in, 2 * fan_in)
    # Each input is looked at once (to build the identity set), not once per resolution.
    assert _CountingInputs.seen == fan_in


def test_run_counts_deduplicated_routed_holds_do_not_require_attention() -> None:
    """Routed item_held findings deduped by the Line inbox do not force needs_attention."""
    from pydantic import ValidationError

    from cruxible_client.contracts.gate_outcome import gate_outcome_for_procedure_run

    held_settled = ClaimsRunSummary(
        written=1,
        revised=0,
        inverse_written=0,
        subjects_created=0,
        re_observed=0,
        no_op=0,
        retired=0,
        surfaced=0,
        downgraded=0,
        skipped={"item_held": 2},
        delivery="settled",
    )

    # First sighting of routed holds creates new inbox items -> needs attention.
    first = run_counts([held_settled], inbox=2, inbox_new=2, holds_routed=True)
    assert (first.held, first.inbox, first.inbox_new, first.inbox_seen_again) == (2, 2, 2, 0)
    assert first.needs_attention is True

    # Routine tick: routed holds deduplicated by only_if_new=True -> no new work.
    deduped = run_counts([held_settled], inbox=0, inbox_new=0, holds_routed=True)
    assert (deduped.held, deduped.inbox, deduped.inbox_new, deduped.inbox_seen_again) == (
        2,
        0,
        0,
        0,
    )
    assert deduped.needs_attention is False

    # Mixed tick: one recurring hold and one brand-new hold -> wakes operator.
    mixed = run_counts([held_settled], inbox=1, inbox_new=1, holds_routed=True)
    assert (mixed.held, mixed.inbox, mixed.inbox_new, mixed.inbox_seen_again) == (2, 1, 1, 0)
    assert mixed.needs_attention is True

    # Unreadable inbox fails closed even when holds were routed.
    unreadable = run_counts([held_settled], inbox=None, holds_routed=True)
    assert (unreadable.held, unreadable.inbox, unreadable.inbox_new) == (2, None, None)
    assert unreadable.needs_attention is True

    # Unknown inbox split with posts fails closed.
    unknown_split = run_counts([held_settled], inbox=1, inbox_new=None, holds_routed=True)
    assert unknown_split.needs_attention is True

    # Cap-truncated routed hold fails closed via inbox_unposted.
    truncated = run_counts(
        [held_settled], inbox=0, inbox_new=0, holds_routed=True, inbox_unposted=1
    )
    assert truncated.inbox_unposted == 1
    assert truncated.needs_attention is True

    # Unrouted holds (default holds_routed=False, e.g. LineFindings(inbox=()) or direct run)
    # fail closed even when inbox=0 or when an unrelated post_inbox terminal only re-sighted items.
    unrouted_default = run_counts([held_settled])
    assert (unrouted_default.held, unrouted_default.inbox, unrouted_default.inbox_new) == (2, 0, 0)
    assert unrouted_default.needs_attention is True

    post_summary = EgressRunSummary(kind="post_inbox", emitted=3)
    unrouted_with_post_inbox = run_counts(
        [post_summary, held_settled], inbox=3, inbox_new=0, holds_routed=False
    )
    assert unrouted_with_post_inbox.needs_attention is True
    routed_with_post_inbox = run_counts(
        [post_summary, held_settled], inbox=3, inbox_new=0, holds_routed=True
    )
    assert routed_with_post_inbox.needs_attention is False

    # RunCounts validation accepts both routed-deduped (False) and unrouted/legacy (True)
    # when held > 0 and all other attention triggers are clear, while keeping every other
    # invariant strict.
    assert RunCounts.model_validate(deduped.model_dump(mode="json")).needs_attention is False
    assert (
        RunCounts.model_validate(unrouted_default.model_dump(mode="json")).needs_attention is True
    )
    for invalid in (
        {"complete": True, "held": 2, "inbox": None, "needs_attention": False},
        {
            "complete": True,
            "held": 2,
            "inbox": 1,
            "inbox_new": 1,
            "inbox_seen_again": 0,
            "needs_attention": False,
        },
        {
            "complete": True,
            "held": 2,
            "inbox": 0,
            "inbox_new": 0,
            "inbox_seen_again": 0,
            "inbox_unposted": 1,
            "needs_attention": False,
        },
        {
            "complete": True,
            "held": 2,
            "refused": 1,
            "inbox": 0,
            "inbox_new": 0,
            "inbox_seen_again": 0,
            "needs_attention": False,
        },
        {
            "complete": False,
            "held": 2,
            "inbox": 0,
            "inbox_new": 0,
            "inbox_seen_again": 0,
            "needs_attention": False,
        },
        {
            "complete": True,
            "held": 0,
            "inbox": 0,
            "inbox_new": 0,
            "inbox_seen_again": 0,
            "needs_attention": True,
        },
    ):
        with pytest.raises(ValidationError):
            RunCounts.model_validate(invalid)

    # GateOutcome translates deduped routed holds cleanly into settled / no_changes,
    # and new or unrouted holds into review_required (attention_required).
    settled_egress = (
        SimpleNamespace(
            verdict="delivered",
            settle_outcome="settled",
            accepted_git_oid="a" * 40,
            proposal_id=None,
            line_open_proposal=None,
            fallback_reason=None,
            target_paths=(),
            outside_scope=(),
        ),
    )
    settled_gate = gate_outcome_for_procedure_run(
        SimpleNamespace(
            status="succeeded",
            counts=deduped,
            terminal_egress=settled_egress,
            terminal=None,
            withheld=None,
        )
    )
    assert settled_gate is not None
    assert (settled_gate.status, settled_gate.cause) == ("settled", "settled")

    no_changes_gate = gate_outcome_for_procedure_run(
        SimpleNamespace(
            status="succeeded",
            counts=deduped,
            terminal_egress=(),
            terminal=None,
            withheld=None,
        )
    )
    assert no_changes_gate is not None
    assert (no_changes_gate.status, no_changes_gate.cause) == ("no_changes", "no_changes")

    review_gate = gate_outcome_for_procedure_run(
        SimpleNamespace(
            status="succeeded",
            counts=first,
            terminal_egress=settled_egress,
            terminal=None,
            withheld=None,
        )
    )
    assert review_gate is not None
    assert (review_gate.status, review_gate.cause) == ("review_required", "attention_required")
