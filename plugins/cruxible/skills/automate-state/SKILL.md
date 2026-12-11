---
name: automate-state
description: Author or adapt Cruxible pipelines, Procedures, Lines, Triggers, Mandates and Runbooks.
---

# Automate state

> Start with `cruxible orient`, `cruxible next`, and `.cruxible/floor/ontology/{lines,procedures,mandates}/`. Author via `cruxible python` typed by `.cruxible/schema.py` (`*Row` in `.cruxible/schema_types.py`). Filter `SDK doc:` or `lines-and-automation.md` with `rg ... | head -40`; skip `advanced-sdk.md` and `cli-reference.md`.

Procedures and Lines keep accepted state aligned at zero LLM tokens, waking `cruxible next` only for review.

## 1. Inspect automation cleanly

- Read live Lines, Procedures, and Mandates directly from `.cruxible/floor/ontology/{lines,procedures,mandates}/<name>.yaml` instead of dumping raw CLI JSON.
- CLI `--json` defaults to compact single-line output. Heavy reads (`get --detail proof|full`, `inbox get`, `line run --full`, `capture read`) auto-export to `.cruxible/inspect/` (`rg` the exported file, pass `--inline`, or use `capture read --metadata-only`).

## 2. Canonical pipeline (`cx.pipeline`, `pipe.test`, `tx.stage`)

```python
from typing import TYPE_CHECKING
from cruxible_client import Cruxible
from cruxible_provider_runtime import decline  # plain sync reducer; no @derive

if TYPE_CHECKING:
    from schema import DecisionRow  # guard schema imports so provider publish stays standalone

def check_scan(feed, policy) -> list[DecisionRow]:  # multi-target: TypedDict of list[*Row]
    data = feed.json() if hasattr(feed, "json") else feed
    if policy.get("value"):  # state_input yields {subject, value, ...}
        raise decline("scan_frozen", "Manual review required")
    return [{"id": r["id"], "status": "active", "depends_on": []} for r in data["items"]]

from schema import ScanPolicy  # authoring script import (outside reducer module)

with Cruxible.connect() as cx:
    pipe = cx.pipeline(
        "sec.check_scan",
        inputs={
            "feed": cx.file_input("feed", capture_contract="sec.raw_scan", logical_source="scan-feed"),
            "policy": cx.state_input("policy", model=ScanPolicy, field="freeze", subject="default"),
        },
        fn=check_scan,
        refusals={"scan_frozen": "Manual review required"},
    )
    rows, verdict = pipe.test(feed={"items": [{"id": "d1"}]}, policy={"subject": "sec.scan_policy/default", "value": False})
    with cx.tx(because="Register sec.check_scan pipeline", accept="never") as tx:
        tx.stage(pipe)  # later pass provider="pkg/0.1.0", mandate="settle", expires="P30D"
```

- `cx.state_input("items", model=M)` (multi-field, no `field=`) auto-synthesizes a governed QueryDefinition and passes uniform `list[dict]` rows (`subject_id` + model fields, including `list[T]`) identically in `pipe.test()` and live `line run`; pass `field="..."` + `subject="id"` for a single-Claim `{subject, value}` view. Use `cx.files_input("feeds", glob="...", max_files=100)` for bounded globs. `CaptureView` exposes `.text` (property), `.decode(...)`, `.raw_bytes`, and `.json()` uniformly across SDK and reducers. Missing `file_input` contracts auto-synthesize in the same proposal.
- Reducers emit plain wire dicts (with `list[T]` directly for `cardinality="many"`, including `[]`) plus optional `holds` (`[{"target", "reason"}]`) to route review items to the Line inbox while settling eligible rows. Procedure revisions automatically clear manual `based_on` pins (`based_on=()`); use `Field(revision_evidence="accumulate")` on fields that must retain primary citations across Line updates. Declared `decline(code, msg)` yields `status="review_required"`.
- Publish updated reducers via `pipe.publish_provider(FILE, wheelhouse=DIR)` (defaults `fn` to the pipeline reducer name and refreshes `pipe`'s coordinate automatically). If additive Contracts/Capabilities return an `Intent`, get that proposal accepted, rebuild `pipe` at the new head, and publish again.
- **Governed succession & mandate replacement:** `tx.stage(pipe, provider=build, carry_lines=True)` carries same-identity Mandates as `propose` (single-tx `renew_mandate=True` is ONLY for observation-only, non-widening renewals). To atomically retire an old settle Mandate and create a new reviewed replacement Mandate (e.g. after schema/scope expansion), pass `replace_mandate="old"`, `mandate="settle"`, `mandate_name="new"`, `scope="from_pipeline"`, and `expires=` or ISO `expires_at="2028-..."` (plus `enable=True` with explicit `line_name=` when carrying multiple Lines). Inspect primary consumed Captures via `cx.run_source_captures(run_id)`. Low-level primitives live in `cruxible_client.advanced`.

## 3. Govern, enable, and dispatch

- Never self-approve; commit `accept="never"`, trust `tx.receipt`, wait once on an independent `reviewer`, and reconcile stale coordinates.
- Enable Lines (`cruxible line enable NAME`) before dispatching. Admit captures with `cx.admit_source_capture(...)`, backfill with `cruxible line evaluate NAME --backfill`, and drain with `cruxible line dispatch NAME` (or `--resolve OCC_ID --because TEXT`).
- **Zero-LLM tick hooks:** inspect `run["gate_outcome"]["status"]` (`settled`, `no_changes`, `proposed`, or `review_required`) from `cruxible line run NAME --json` instead of snapshotting `cx.list(...)` before and after every tick.
