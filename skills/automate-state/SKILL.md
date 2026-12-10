---
name: automate-state
description: Author or adapt Cruxible pipelines, Procedures, Lines, Triggers, Mandates and Runbooks.
---

# Automate state

> Start with `cruxible orient`, `cruxible next`, and `.cruxible/floor/`. Author through `cruxible python` typed by `.cruxible/schema.py`. Check `python-sdk.md` (`SDK doc:` from `cruxible orient`) first, then `lines-and-automation.md` in `Docs:` if needed (`rg ... | head -40`; skip `advanced-sdk.md` and `cli-reference.md` unless needed).

Procedures and Lines keep accepted state aligned with reality at zero LLM tokens, waking `cruxible next` only for review.

## 1. Inspect live state and keep sessions lean

- Accepted state and `.cruxible/floor/` are the durable memory; avoid parallel session logs or re-reading old one-off scripts.
- Run `cruxible orient` and `cruxible next`, and inspect `.cruxible/schema.py` (`*Row` `TypedDict`s for pipeline reducers). Filter JSON inline instead of writing temp files.
- Point to source material rather than copying raw fast-moving payloads into Claims; hold only coarse durable facts and preserve exact provenance.

## 2. Canonical pipeline (`cx.pipeline`, `pipe.test`, `tx.stage`)

```python
from __future__ import annotations

from typing import TYPE_CHECKING

from cruxible_client import Cruxible
from cruxible_provider_runtime import decline  # plain sync reducer; no @derive decorator

if TYPE_CHECKING:
    from schema import DecisionRow  # guard schema imports so provider publish stays standalone

def check_scan(feed, policy) -> list[DecisionRow]:  # multi-target: TypedDict of list[*Row]
    data = feed.json() if hasattr(feed, "json") else feed
    if policy.get("value"):  # state_input(model=..., field=...) supplies {subject, value, ...}
        raise decline("scan_frozen", "Manual review required")
    return [{"id": r["id"], "status": "active", "depends_on": []} for r in data["items"]]

from schema import ScanPolicy  # authoring script import (not inside published reducer module)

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
    rows, verdict = pipe.test(
        feed={"items": [{"id": "d1"}]},
        policy={"subject": "sec.scan_policy/default", "value": False},
    )
    with cx.tx(because="Register sec.check_scan pipeline", accept="never") as tx:
        tx.stage(pipe)  # later pass provider="pkg/0.1.0", mandate="settle", expires="P30D" to bind Line
```

- `cx.state_input(name, model=M, field="...")` yields one Claim view record (`{"subject": ..., "value": ...}`) and requires `subject="id"` (or adds a `<name>_subject` Line parameter); use `query="domain.query_name"` for a multi-Subject row list. In standalone reducer modules passed to `cruxible provider publish`, keep `schema` `*Row` imports under `if TYPE_CHECKING:`.

- Missing `cx.file_input(...)` `CaptureContract`s are auto-synthesized (`shape="foreign_span"`, `grade="observed"`) and included in the same proposal; compatible existing contracts are reused intact. Multiple `tx.stage(...)` calls in one `cx.tx` automatically deduplicate shared pipeline definitions across parameterized Lines.
- Reducers emit plain wire dicts (never `Subject` instances), with `list[T]` directly for `cardinality="many"` fields (including `[]`). Declared `decline(code, message)` produces `GateOutcome` `status="review_required"`.
- In 0.7.2, publish a changed reducer with `pipe.publish_provider(FILE, wheelhouse=DIR)`. When the new reducer needs additive Contracts or a Capability, the SDK submits those definitions first. If it returns an `Intent`, have its proposal reviewed and accepted, rebuild the pipeline draft at the new head, and publish again. CLI callers can select an accepted version with `cruxible provider publish FILE --pipeline NAME --capability NAME.reduce@2 --wheelhouse DIR --yes`.
- After accepting the provider registration, build a fresh pipeline draft and call `tx.stage(pipe, provider=build, carry_lines=True)` with the exact `install.build`. Omit `provider=` to keep a fitting Line binding. Carried Mandates default to `propose`. To restore the prior settle scope after succession, use `tx.renew_mandate(name, grants="settle", expires="P30D")` in a new reviewed transaction. An explicit same-transaction settle renewal takes `renew_mandate=True` and `expires=` or `expires_at=`. Scope overrides with `line_name=` and retire a Mandate with `mandate="none"`.
- Legacy/low-level options (`pipe.preview()`, `pipe.submit()`, `pipe.bind_line(...)`, `ChangeSetDraft.merge(...)`, `ProcedureSequence`, and `@derive` for non-`--pipeline` modules) remain available under `cruxible_client.advanced` only for kits, shared capabilities, or custom DAGs.

## 3. Govern, enable, dispatch, and evolve

- Never self-approve proposals (even with auth off). Commit with `accept="never"`, trust `tx.receipt` instead of dumping full `proposal review` in the writer session, and wait once on an independent `reviewer` rather than polling `cruxible proposal list`. Reconcile stale-coordinate refusals against the new head instead of blindly retrying.
- Enable a Line (`cruxible line enable NAME`) before dispatching; manual `cruxible line dispatch NAME` refuses with `line_not_enabled` while disabled. Admit observations with `cx.admit_source_capture(...)`, backfill pre-Line arrivals with `cruxible line evaluate NAME --backfill`, and drain obligations with `cruxible line dispatch NAME` (or `--resolve OCC_ID --because TEXT`).
- Evolve via `tx.stage(...)` succession, `cx.automation(name).succeed(procedure=..., carry_lines=True).preview()`, or `cx.line(name).renew_mandate(...).preview()`.
