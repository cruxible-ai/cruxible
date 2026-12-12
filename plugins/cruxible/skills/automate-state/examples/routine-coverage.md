# Routine coverage and structured holds (worked example)

Cruxible enforces declared contracts and settlement authority; the authored **Procedure** decides whether observed inputs fall inside the routine work it knows how to settle.

- **Observed coverage is not schema validity:** A valid JSON shape or open model can still carry unexpected keys, novel categories, or an empty batch when a record is required.
- **Observe the relevant set when extra files matter:** A single `cx.file_input(...)` cannot see unbound sibling or nested files. Bind the relevant directory with `cx.files_input("incoming", glob="incoming/**/*", max_files=20)` and check `view.coordinate["relative_path"]` positively before parsing.
- **Structured hold with retained evidence and zero decision writes:** When coverage is uncertain, `raise decline("coverage_uncertain", ..., repair=...)` (declared in `refusals={...}`). That returns `GateOutcome(status="review_required", cause="declared_domain_refusal", retryable=False, written_coordinate=None)` — making zero decision writes while retaining the observed workspace Captures (`cx.run_source_captures(run.run_id)`).
- **Whole-run hold vs. per-item `holds`:** Use `decline(...)` when arrival-level coverage is uncertain so nothing settles. Use per-item `holds` (`{"parts": [...], "holds": [{"target", "reason"}]}`) only when verified routine rows may settle while specific known-shape items route to the Line inbox (and emit zero rows if whole-run coverage is uncertain).

## 1. Fail-closed reducer (`routine_coverage_reducer.py`)

```python
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from cruxible_provider_runtime import decline

if TYPE_CHECKING:
    from schema import PartRow

EXPECTED_FILES = frozenset({"incoming/batch.json"})
ALLOWED_TOP_KEYS = frozenset({"schema_version", "batch_id", "items"})
ALLOWED_ITEM_KEYS = frozenset({"id", "kind", "state"})
ROUTINE_KINDS = frozenset({"standard", "replacement"})
ROUTINE_STATES = frozenset({"available", "backordered", "discontinued"})


def _hold(
    message: str,
    *,
    affected: list[str] | None = None,
    repair: str = "Inspect retained source Captures before settling or widening coverage.",
) -> None:
    kwargs: dict[str, Any] = {"repair": repair}
    if affected:
        kwargs["affected_identities"] = affected
    raise decline("coverage_uncertain", message, **kwargs)


def _member_path(member: Any) -> str:
    if hasattr(member, "coordinate"):
        coord = member.coordinate
        path = coord.get("relative_path") if isinstance(coord, dict) else None
        if isinstance(path, str) and path:
            return path
        _hold("Observed file Capture is missing relative_path metadata.")
    if isinstance(member, dict):
        path = member.get("path")
        if isinstance(path, str) and path:
            return path
    _hold("Observed input member has an unrecognized path shape.")
    raise AssertionError("unreachable")


def _member_json(member: Any, path: str) -> Any:
    if hasattr(member, "json"):
        try:
            return member.json()
        except Exception as exc:
            _hold(f"Observed file {path!r} is not valid JSON: {exc}")
    if isinstance(member, dict) and "body" in member:
        return member["body"]
    _hold(f"Observed file {path!r} has no readable JSON body.")
    raise AssertionError("unreachable")


def reduce_catalog_batch(incoming: list[Any], policy: Any) -> list[PartRow]:
    """Settle only positively recognized routine catalog batches; hold on uncertain coverage."""
    if not isinstance(policy, dict) or not isinstance(policy.get("value"), bool):
        _hold(
            "Required governed sync policy claim is absent or non-boolean.",
            repair="Confirm catalog.sync_policy/default#paused before re-running.",
        )
    if policy["value"]:
        subject = policy.get("subject")
        affected = [subject] if isinstance(subject, str) and subject else []
        raise decline(
            "automation_paused",
            "Catalog automation is paused by governed policy.",
            affected_identities=affected,
            repair="Clear catalog.sync_policy/default#paused before re-running.",
        )

    if not isinstance(incoming, list):
        _hold("Observed incoming file set is not a list.")

    by_path: dict[str, Any] = {}
    for member in incoming:
        path = _member_path(member)
        if path in by_path:
            _hold(f"Duplicate observed path {path!r} in incoming set.")
        by_path[path] = member

    observed_paths = frozenset(by_path)
    unexpected_files = sorted(observed_paths - EXPECTED_FILES)
    if unexpected_files:
        _hold(f"Unmodeled file(s) in observed set: {', '.join(unexpected_files)}.")
    missing_files = sorted(EXPECTED_FILES - observed_paths)
    if missing_files:
        _hold(f"Missing required input file(s): {', '.join(missing_files)}.")

    payload = _member_json(by_path["incoming/batch.json"], "incoming/batch.json")
    if not isinstance(payload, dict):
        _hold("Expected a JSON object in incoming/batch.json.")

    unexpected_top = sorted(set(payload) - ALLOWED_TOP_KEYS)
    if unexpected_top:
        _hold(f"Unexpected top-level key(s): {', '.join(unexpected_top)}.")
    missing_top = sorted(ALLOWED_TOP_KEYS - set(payload))
    if missing_top:
        _hold(f"Missing required top-level key(s): {', '.join(missing_top)}.")

    version = payload["schema_version"]
    if type(version) is not int or version != 1:
        _hold(f"Unsupported schema_version {version!r}; only routine v1 is covered.")
    batch_id = payload["batch_id"]
    if not isinstance(batch_id, str) or not batch_id.strip():
        _hold("Required batch_id must be a non-empty string.")

    items = payload["items"]
    if not isinstance(items, list) or not items:
        _hold("Required 'items' record list is absent or empty.")

    rows: list[PartRow] = []
    seen_ids: set[str] = set()
    for idx, record in enumerate(items):
        if not isinstance(record, dict):
            _hold(f"Record items[{idx}] is not a JSON object.")
        unexpected_keys = sorted(set(record) - ALLOWED_ITEM_KEYS)
        if unexpected_keys:
            _hold(f"Unexpected key(s) in items[{idx}]: {', '.join(unexpected_keys)}.")
        missing_keys = sorted(ALLOWED_ITEM_KEYS - set(record))
        if missing_keys:
            _hold(f"Missing required key(s) in items[{idx}]: {', '.join(missing_keys)}.")

        part_id = record["id"]
        if not isinstance(part_id, str) or not part_id.strip() or part_id != part_id.strip():
            _hold(f"Record items[{idx}] has a missing or blank 'id'.")
        if part_id in seen_ids:
            _hold(
                f"Duplicate part id {part_id!r} in incoming/batch.json.",
                affected=[f"catalog.part/{part_id}"],
            )
        seen_ids.add(part_id)

        kind = record["kind"]
        if not isinstance(kind, str) or kind not in ROUTINE_KINDS:
            _hold(
                f"Uncovered item kind {kind!r} on {part_id}.",
                affected=[f"catalog.part/{part_id}"],
            )
        state = record["state"]
        if not isinstance(state, str) or state not in ROUTINE_STATES:
            _hold(
                f"Uncovered item state {state!r} on {part_id}.",
                affected=[f"catalog.part/{part_id}"],
            )

        rows.append({"id": part_id, "state": state})
    return rows
```

## 2. Pipeline wiring, offline `pipe.test`, and retained evidence

```python
from cruxible_client import Cruxible
from routine_coverage_reducer import reduce_catalog_batch
from schema import SyncPolicy

with Cruxible.connect() as cx:
    pipe = cx.pipeline(
        "catalog.routine_sync",
        inputs={
            "incoming": cx.files_input(
                "incoming",
                glob="incoming/**/*",
                capture_contract="catalog.incoming_raw",
                logical_source="catalog.incoming",
                max_files=20,
            ),
            "policy": cx.state_input(
                "policy", model=SyncPolicy, field="paused", subject="default"
            ),
        },
        fn=reduce_catalog_batch,
        refusals={
            "automation_paused": "Catalog automation is paused by governed policy.",
            "coverage_uncertain": "Observed inputs fall outside positively recognized routine coverage.",
        },
    )

    # Routine arrival settles cleanly.
    rows, ok = pipe.test(
        incoming=[
            {
                "path": "incoming/batch.json",
                "body": {
                    "schema_version": 1,
                    "batch_id": "b-001",
                    "items": [{"id": "part-101", "kind": "standard", "state": "available"}],
                },
            }
        ],
        policy={"subject": "catalog.sync_policy/default", "value": False},
    )
    assert ok.status == "settled" and rows == {
        "part": [{"id": "part-101", "state": "available"}]
    }

    # Unmodeled sibling file holds with zero emitted rows.
    held_rows, held = pipe.test(
        incoming=[
            {
                "path": "incoming/batch.json",
                "body": {
                    "schema_version": 1,
                    "batch_id": "b-002",
                    "items": [{"id": "part-101", "kind": "standard", "state": "available"}],
                },
            },
            {"path": "incoming/notes/extra.md", "body": "manual exception"},
        ],
        policy={"subject": "catalog.sync_policy/default", "value": False},
    )
    assert held_rows is None
    assert (held.status, held.cause, held.code) == (
        "review_required",
        "declared_domain_refusal",
        "coverage_uncertain",
    )

    # On a live held Line run, inspect retained primary evidence without decision writes:
    #   run = cx.line("catalog.routine_sync").run()
    #   assert run.gate_outcome.status == "review_required"
    #   assert run.gate_outcome.written_coordinate is None
    #   captures = cx.run_source_captures(run.run_id)  # primary observed workspace files
    #   observed_paths = [cap.path for cap in captures]
```
