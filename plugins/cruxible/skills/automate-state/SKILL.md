---
name: automate-state
description: Author or adapt Cruxible pipelines, Procedures, Lines, Triggers, Mandates and Runbooks.
---

# Automate state

Start with `cruxible orient`, `cruxible next` and `.cruxible/floor/ontology/{lines,procedures,mandates}/`. Run `cruxible python` with `.cruxible/schema.py`. Search `lines-and-automation.md` and heavy exports in `.cruxible/inspect/` with `rg`.

## Test and stage a pipeline

Save the standalone reducer as `reducer.py`.

```python
from __future__ import annotations
from typing import TYPE_CHECKING
from cruxible_provider_runtime import decline  # plain sync reducer; no @derive

if TYPE_CHECKING:
    from schema import PartRow  # guard schema imports so provider publish stays standalone

def sync_batch(feed, policy) -> list[PartRow]:
    if not isinstance(policy, dict) or not isinstance(policy.get("value"), bool):
        raise decline("coverage_uncertain", "Policy absent or non-boolean")
    if policy["value"]:
        raise decline("sync_paused", "Manual review required")
    try:
        data = feed.json() if hasattr(feed, "json") else feed
    except ValueError:
        raise decline("coverage_uncertain", "Unreadable JSON payload") from None
    items = data.get("items") if isinstance(data, dict) and set(data) == {"items"} else None
    if not isinstance(items, list) or not items or not all(
        isinstance(r, dict) and set(r) == {"id"} and isinstance(r["id"], str) and r["id"].strip() for r in items
    ):
        raise decline("coverage_uncertain", "Outside routine coverage")
    return [{"id": r["id"], "state": "available", "tags": []} for r in items]
```

Keep SDK imports in a separate registration script.

```python
from cruxible_client import Cruxible, Emit
from reducer import sync_batch
from schema import Part, SyncPolicy

with Cruxible.connect() as cx:
    pipe = cx.pipeline(
        "catalog.sync_batch",
        inputs={
            "feed": cx.file_input("feed", path="feeds/batch.json"),
            "policy": cx.state_input("policy", model=SyncPolicy, field="paused", subject="default"),
        },
        fn=sync_batch,
        output=Emit(Part, fields=("state", "tags"), role="normative"),
        refusals={"sync_paused": "Paused by policy", "coverage_uncertain": "Outside routine coverage"},
    )
    res = pipe.test()  # declared workspace files and live state, no writes
    trial = pipe.test(feed={"items": [{"id": "p1"}]})  # keep the live policy
    with cx.tx(because="Register catalog.sync_batch pipeline", accept="never") as tx:
        tx.stage(pipe, mandate="settle", expires="P30D")
```

- `file_input` defaults both contract and logical source to `feed.raw` here. Add `model=MyPayload` to validate in tests and live runs.
- `Emit` defaults to observation (use `outputs={"name": Emit(...), ...}` to update multiple Subject kinds). Default Subject fields permit normative writes only. Choose `role="normative"` explicitly for those fields or declare observation fields with their CaptureContracts.
- `cx.state_input("items", model=M)` yields rows with lowercase `subject_id` and authored fields. Always emit the authored key (`row["id"]` or the declared key field), never `subject_id`. A single `field=` with `subject=` yields `{subject, value}`.
- Reducers return wire dicts (`list[T]` for `cardinality="many"`, including `[]`) + optional `holds` (`[{"target", "reason"}]`). Revisions clear `based_on`; use `Field(revision_evidence="accumulate")` to keep citations.
- `tx.stage` bundles code, Procedure, Line and Mandate. Or use `cruxible pipeline plan|test|stage|replay TARGET`. Generate row types with `pipe.write_types(cx)`.
- `carry_lines=True` carries Mandates as propose. Reserve `renew_mandate=True` for non-widening observation renewals. For settle succession use `replace_mandate="old"`, `mandate="settle"`, `mandate_name="new"`, `scope="from_pipeline"` and `expires=`. Names must match lowercase `^[a-z][a-z0-9_.-]+$` and `mandate_name != replace_mandate`.

## Routine coverage and holds

- Cruxible enforces authority. Reducers must check keys, values and non-empty batches. To catch extra files, use `cx.files_input("incoming", glob="incoming/**/*", max_files=...)` and check `view.coordinate["relative_path"]`.
- `raise decline("coverage_uncertain", ...)` yields `review_required` with `cause="declared_domain_refusal"` and `written_coordinate=None`. Inspect `cx.run_source_captures(run_id)`. See [coverage](examples/routine-coverage.md) and [hold transitions](examples/routine-hold-transitions.md).

## Govern and dispatch

- Use `accept="never"`, check `tx.receipt` and wait for independent review. Never self-approve.
- Enable Lines with `cruxible line enable NAME`, backfill with `cruxible line evaluate NAME --backfill`, drain with `cruxible line dispatch NAME`.
- For a registered external source, call `cx.admit_source_capture(source_id, capture_contract="feed.raw", content=raw_bytes)` before parsing or running the Line. An observed-only contract can retain malformed deliveries even if the Mandate expired. Keep the returned `.capture_digest` instead of a separate archive or raw-input Subjects.
- **Zero-LLM hooks** — use one `cruxible python` process with `with Cruxible.connect() as cx:`, `cx.line(name).run().gate_outcome` and `cx.next().status`. For CLI hooks use `cruxible line run NAME --json` (about 1 KB), never `--full` (about 200 KB). Read `gate_outcome["status"]` and optional `gate_outcome["code"]` even on exit 1. Route `review_required` to review and `operational_failure` to recovery. Treat a missing outcome as unknown. Never substring-match `json.dumps(run)`.
- Check `next --json` for `status["blocking"]` and `status["held"]` separately. Keep expiry warnings visible. `total_items` includes advisories so a count alone should never wake a reviewer.
