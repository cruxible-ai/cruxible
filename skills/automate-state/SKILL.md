---
name: automate-state
description: Author or adapt Cruxible pipelines, Procedures, Lines, Triggers, Mandates and Runbooks.
---

# Automate state

> Start with `cruxible orient`, `cruxible next`, and `.cruxible/floor/ontology/{lines,procedures,mandates}/`. Author via `cruxible python` typed by `.cruxible/schema.py` (`*Row` in `.cruxible/schema_types.py`). Filter `SDK doc:` or `lines-and-automation.md` with `rg ... | head -40`; skip `advanced-sdk.md` and `cli-reference.md`.

Procedures and Lines keep accepted state aligned at zero LLM tokens, waking `cruxible next` only for review.

## 1. Inspect automation

- Read Lines, Procedures, Mandates from `.cruxible/floor/ontology/{lines,procedures,mandates}/<name>.yaml` instead of CLI JSON.
- CLI `--json` is single-line. Heavy reads (`get --detail proof|full`, `inbox get`, `line run --full`, `capture read`) auto-export to `.cruxible/inspect/` (`rg`, `--inline`, or `--metadata-only`).

## 2. Canonical pipeline (`cx.pipeline`, `pipe.test`, `tx.stage`)

```python
from __future__ import annotations
from typing import TYPE_CHECKING
from cruxible_client import Cruxible
from cruxible_provider_runtime import decline  # plain sync reducer; no @derive

if TYPE_CHECKING:
    from schema import PartRow  # guard schema imports so provider publish stays standalone

def sync_batch(feed, policy) -> list[PartRow]:  # multi-target: TypedDict of list[*Row]
    if not isinstance(policy, dict) or not isinstance(policy.get("value"), bool):
        raise decline("coverage_uncertain", "Policy absent or non-boolean")
    if policy["value"]:  # state_input yields {subject, value, ...}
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

- `cx.state_input("items", model=M)` (no `field=`) yields `list[dict]` (`subject_id` + fields, `list[T]`) in `pipe.test()` and `line run`; `field="..."` + `subject="id"` yields `{subject, value}`. `CaptureView` has `.text`, `.decode(...)`, `.raw_bytes`, `.json()`. Missing `file_input` contracts auto-synthesize.
- Reducers return wire dicts (`list[T]` for `cardinality="many"`, including `[]`) plus optional `holds` (`[{"target", "reason"}]`) for inbox holds while settling eligible rows. Revisions clear `based_on`; use `Field(revision_evidence="accumulate")` to keep citations.
- Publish via `pipe.publish_provider(FILE, wheelhouse=DIR)` (defaults `fn` to reducer name, refreshes `pipe`). If additive Contracts/Capabilities return `Intent`, accept it, rebuild `pipe` at head, and re-publish.
- **Succession & mandates:** `tx.stage(pipe, provider=build, carry_lines=True)` carries Mandates as `propose` (`renew_mandate=True` ONLY for non-widening observation renewals). Replace settle Mandates via `replace_mandate="old"`, `mandate="settle"`, `mandate_name="new"`, `scope="from_pipeline"`, `expires=` / `expires_at="2028-..."` (`enable=True`, `line_name=` for multiple Lines). Advanced: `cruxible_client.advanced`.

## 3. Positive routine coverage and structured holds

- **Cruxible vs. Procedure:** Cruxible enforces contracts/authority; the Procedure decides routine coverage.
- **Coverage != schema validity:** Open models still allow unexpected keys, novel values, or empty batches; `cx.file_input(...)` misses unbound files.
- **Observe the set, match positively:** If extra files matter, bind `cx.files_input("incoming", glob="incoming/**/*", max_files=...)` and check `view.coordinate["relative_path"]` before parsing. Allowlist keys, require non-empty records, match routine values positively.
- **Structured hold, zero writes, retained evidence:** On uncertain coverage, `raise decline("coverage_uncertain", ..., repair=...)` (`refusals={...}`) -> `GateOutcome(status="review_required", cause="declared_domain_refusal", retryable=False, written_coordinate=None)` + retained Captures (`cx.run_source_captures(run_id)`). Examples: [routine-coverage.md](examples/routine-coverage.md), [routine-hold-transitions.md](examples/routine-hold-transitions.md).

## 4. Govern, enable, and dispatch

- Never self-approve; commit `accept="never"`, trust `tx.receipt`, wait once on an independent `reviewer`, reconcile stale coordinates.
- Enable Lines (`cruxible line enable NAME`) first. Admit captures via `cx.admit_source_capture(...)`, backfill via `cruxible line evaluate NAME --backfill`, drain via `cruxible line dispatch NAME` (`--resolve OCC_ID --because TEXT`).
- **Zero-LLM hooks:** check `run["gate_outcome"]["status"]` (`settled`, `no_changes`, `proposed`, `review_required`) from `cruxible line run NAME --json` instead of `cx.list(...)`.
