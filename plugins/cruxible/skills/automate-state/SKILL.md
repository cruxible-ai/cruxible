---
name: automate-state
description: Author or adapt Cruxible pipelines, Procedures, Lines, Triggers, Mandates and Runbooks.
---

# Automate state

> Start with `cruxible orient`, `cruxible next`, and `.cruxible/floor/ontology/{lines,procedures,mandates}/`. Author via `cruxible python` typed by `.cruxible/schema.py` (`*Row` in `.cruxible/schema_types.py`). Filter `SDK doc:` or `lines-and-automation.md` with `rg ... | head -40`; skip `advanced-sdk.md` and `cli-reference.md`.

Procedures and Lines keep accepted state aligned at zero LLM tokens, waking `cruxible next` only for review.

## 1. Inspect automation cleanly

- Read Lines, Procedures, and Mandates from `.cruxible/floor/ontology/{lines,procedures,mandates}/<name>.yaml` instead of dumping CLI JSON.
- CLI `--json` is single-line output. Heavy reads (`get --detail proof|full`, `inbox get`, `line run --full`, `capture read`) auto-export to `.cruxible/inspect/` (`rg` the file, `--inline`, or `capture read --metadata-only`).

## 2. Canonical pipeline (`cx.pipeline`, `pipe.test`, `tx.stage`)

```python
from typing import TYPE_CHECKING
from cruxible_client import Cruxible
from cruxible_provider_runtime import decline  # plain sync reducer; no @derive

if TYPE_CHECKING:
    from schema import PartRow  # guard schema imports so provider publish stays standalone

def sync_batch(feed, policy) -> list[PartRow]:  # multi-target: TypedDict of list[*Row]
    if policy.get("value"):  # state_input yields {subject, value, ...}
        raise decline("sync_paused", "Manual review required")
    data = feed.json() if hasattr(feed, "json") else feed
    items = data.get("items") if isinstance(data, dict) and set(data) == {"items"} else None
    if not isinstance(items, list) or not items or not all(
        isinstance(r, dict) and set(r) == {"id"} and isinstance(r["id"], str) and r["id"] for r in items
    ):
        raise decline("coverage_uncertain", "Payload outside routine coverage")
    return [{"id": r["id"], "state": "available", "tags": []} for r in items]

from schema import SyncPolicy  # authoring script import (outside reducer module)

with Cruxible.connect() as cx:
    pipe = cx.pipeline(
        "catalog.sync_batch",
        inputs={
            "feed": cx.file_input("feed", capture_contract="catalog.raw_batch", logical_source="batch-feed"),
            "policy": cx.state_input("policy", model=SyncPolicy, field="paused", subject="default"),
        },
        fn=sync_batch,
        refusals={"sync_paused": "Paused by policy", "coverage_uncertain": "Outside routine coverage"},
    )
    rows, verdict = pipe.test(feed={"items": [{"id": "p1"}]}, policy={"subject": "catalog.sync_policy/default", "value": False})
    with cx.tx(because="Register catalog.sync_batch pipeline", accept="never") as tx:
        tx.stage(pipe)  # later pass provider="pkg/0.1.0", mandate="settle", expires="P30D"
```

- `cx.state_input("items", model=M)` (no `field=`) returns `list[dict]` (`subject_id` + fields, including `list[T]`) identically in `pipe.test()` and live `line run`; pass `field="..."` + `subject="id"` for `{subject, value}`. `CaptureView` exposes `.text`, `.decode(...)`, `.raw_bytes`, and `.json()`. Missing `file_input` contracts auto-synthesize.
- Reducers emit wire dicts (`list[T]` for `cardinality="many"`, including `[]`) plus optional `holds` (`[{"target", "reason"}]`) to route known-shape items to the Line inbox while settling eligible rows. Revisions clear manual `based_on` pins; use `Field(revision_evidence="accumulate")` to keep citations.
- Publish via `pipe.publish_provider(FILE, wheelhouse=DIR)` (defaults `fn` to reducer name, refreshes `pipe`). If additive Contracts/Capabilities return an `Intent`, accept it, rebuild `pipe` at head, and re-publish.
- **Succession & mandates:** `tx.stage(pipe, provider=build, carry_lines=True)` carries Mandates as `propose` (`renew_mandate=True` is ONLY for non-widening observation renewals). Replace a settle Mandate atomically via `replace_mandate="old"`, `mandate="settle"`, `mandate_name="new"`, `scope="from_pipeline"`, and `expires=` / `expires_at="2028-..."` (plus `enable=True`, `line_name=` for multiple Lines). Low-level APIs: `cruxible_client.advanced`.

## 3. Positive routine coverage and structured holds

- **Cruxible vs. Procedure:** Cruxible enforces contracts and authority; the Procedure decides whether observed inputs fall in routine coverage.
- **Coverage != schema validity:** Valid shapes or open models allow unexpected keys, novel values, or empty required records; single `cx.file_input(...)` misses unbound extra files.
- **Observe the set, match positively:** When extra files matter, bind `cx.files_input("incoming", glob="incoming/**/*", max_files=...)` and verify `view.coordinate["relative_path"]` before parsing. Allowlist keys, require non-empty records when needed, and match routine values positively instead of denylisting.
- **Structured hold, zero writes, retained evidence:** On uncertain coverage, `raise decline("coverage_uncertain", ..., repair=...)` (`refusals={...}`), yielding `GateOutcome(status="review_required", cause="declared_domain_refusal", retryable=False, written_coordinate=None)` with zero writes and retained Captures (`cx.run_source_captures(run_id)`). Full example: [examples/routine-coverage.md](examples/routine-coverage.md).

## 4. Govern, enable, and dispatch

- Never self-approve; commit `accept="never"`, trust `tx.receipt`, wait once on an independent `reviewer`, and reconcile stale coordinates.
- Enable Lines (`cruxible line enable NAME`) before dispatch. Admit captures via `cx.admit_source_capture(...)`, backfill with `cruxible line evaluate NAME --backfill`, and drain via `cruxible line dispatch NAME` (`--resolve OCC_ID --because TEXT`).
- **Zero-LLM tick hooks:** inspect `run["gate_outcome"]["status"]` (`settled`, `no_changes`, `proposed`, `review_required`) from `cruxible line run NAME --json` instead of snapshotting `cx.list(...)` around ticks.
