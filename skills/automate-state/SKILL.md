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
    from schema import PartRow

def sync_batch(feed, policy) -> list[PartRow]:
    if not isinstance(policy, dict) or not isinstance(policy.get("value"), bool):
        raise decline("coverage_uncertain", "Policy absent or non-boolean")
    if policy["value"]:
        raise decline("sync_paused", "Manual review required", repair="Check the pause policy")
    try:
        data = feed.json()
    except ValueError:
        raise decline("coverage_uncertain", "Unreadable JSON payload") from None
    items = data.get("items") if isinstance(data, dict) and set(data) == {"items"} else None
    if not isinstance(items, list) or not items or not all(
        isinstance(r, dict) and set(r) == {"id"} and isinstance(r["id"], str) and r["id"].strip()
        for r in items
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
    feed = {"items": [{"id": "p1"}]}
    trial = pipe.test(feed=feed, policy={"value": False})
    assert trial.status == "would_write"
    assert trial.writes["part"] == [{"id": "p1", "state": "available", "tags": []}]
    trial = pipe.test(feed=feed, policy={"value": True})
    assert trial.status == "refused" and not trial.writes
    assert trial.refusal and trial.refusal.code == "sync_paused"

    with cx.tx(because="Register catalog sync", accept="never") as tx:
        tx.stage(pipe, mandate="settle", expires="P30D")
```

- `pipe.test()` reads omitted files and state without writing. File overrides also expose `.json()`. Here `file_input` defaults contract and logical source to `feed.raw`. Add `model=MyPayload` for test and live validation.
- `cx.state_input("items", model=M)` returns canonical `subject_id`, the authored key and present model fields per row. Narrowing with `fields=` preserves the key. Emit `row["id"]` by default or every declared `Field(key=True)` (including composite keys), never `subject_id`. Single `field=` plus `subject=` gives `{subject, value}`.
- `Emit` defaults to observation. Use `role="normative"` for default Subject fields. You can emit only new or changed rows. Omitted Subjects and Claims persist. Use lists for many-valued fields, including `[]`. Revisions clear `based_on`. Set `Field(revision_evidence="accumulate")` to retain citations.
- `tx.stage` bundles code, Procedure, Line and Mandate. Use `outputs={"name": Emit(...), ...}` for multiple kinds. See `cruxible pipeline plan|test|stage|replay TARGET` and `pipe.write_types(cx)`.
- `carry_lines=True` carries Mandates as propose. Reserve `renew_mandate=True` for non-widening observation renewals. For settle succession use `replace_mandate="old"`, `mandate="settle"`, `mandate_name="new"`, `scope="from_pipeline"` and `expires=`. Use distinct names matching `^[a-z][a-z0-9_.-]+$`.

## Routine coverage and holds

- Check keys, values and non-empty batches. To detect extra files use `cx.files_input("incoming", glob="incoming/**/*", max_files=20)` and verify `view.coordinate["relative_path"]`.
- For uncertain [coverage](examples/routine-coverage.md), `raise decline("coverage_uncertain", ..., repair=...)` stops the run. Live Lines report `review_required`, `cause="declared_domain_refusal"`, `written_coordinate=None`. Inspect `cx.run_source_captures(run_id)`.
- To request a repair, return eligible rows alongside `"holds": [{"target": "part/p1", "reason": "verify count"}]`. [Edge-trigger holds](examples/routine-hold-transitions.md) by recording a fingerprint of blocking causes. Notify on new or changed causes. On an acknowledged repeat, keep the block and emit no rows or holds for it. Clear only after repair.

## Govern and dispatch

- Check `tx.receipt` and await independent review. Never self-approve.
- Enable with `cruxible line enable NAME`, backfill with `cruxible line evaluate NAME --backfill`, drain with `cruxible line dispatch NAME`.
- Before parsing a registered source, call `cx.admit_source_capture(source_id, capture_contract="feed.raw", content=raw_bytes)`. Keep its `.capture_digest`. Observed-only contracts can retain malformed deliveries after Mandate expiry.
- In one `cruxible python` connection check `cx.line(name).run().gate_outcome` and `cx.next().status`. For CLI hooks use `cruxible line run NAME --json` without `--full`. Read `gate_outcome["status"]` and optional `code` even on exit 1. Route `review_required` to review and `operational_failure` to recovery. Missing means unknown.
- Check `next --json` for `status["blocking"]` and `status["held"]` separately. Keep expiry warnings visible. Never wake solely on `total_items`, which includes advisories.
