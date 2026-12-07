---
name: automate-state
description: Author or adapt Cruxible pipelines, Procedures, Lines, Triggers, Mandates and Runbooks.
---

# Automate state

> Start with `cruxible orient`, `cruxible next`, and `.cruxible/floor/`. Author through `cruxible python` (typed by `.cruxible/schema.py`). For exact syntax, grep `Docs:` (`cruxible orient`) with `rg ... | head -40` and skip `advanced-sdk.md` / `cli-reference.md` unless you need low-level details.

Procedures and Lines keep accepted state aligned with reality at zero LLM tokens, waking `cruxible next` only for review.

## 1. Inspect live state first

- Run `cruxible orient` and `cruxible next`, and check `.cruxible/floor/`.
- Grep `Docs:` (`lines-and-automation.md`) and `SDK doc:` (`python-sdk.md`) for the construct you need.

## 2. Primary path: declarative pipelines (`cx.pipeline`) and `tx.stage`

- Use `cx.pipeline(name, inputs=..., outputs=..., fn=..., refusals=...)` as the single primary automation surface: pass `fn=` to validate parameter names and infer outputs from `*Row` `TypedDict`s (generated in `.cruxible/schema.py`) or `Subject` return types, or pass explicit `outputs=` via `Model.emit(cx, ...)` / `cx.target(...)` (reducers emit `list[T]` directly for `cardinality="many"` fields). Declare inputs with `cx.file_input(...)`, `cx.source_input(...)`, and `cx.state_input(..., model=Model, field="...")` (explicit `field=` required). Declare typed refusals with `raise decline(code, message)` from `cruxible_provider_runtime` (producing `GateOutcome` `status="review_required"`).
- Check reducers locally with `pipe.test(**inputs)` before publishing. Publish plain synchronous reducers with `cruxible provider publish FILE --pipeline NAME --yes --json [--offline ...]` (or `pipe.publish_provider(FILE)`); do not decorate `--pipeline` reducers with `@derive`.
- Stage atomic single-proposal pipeline registration or succession (plus `settle` Mandate renewal when `renew_mandate=True`) with `with cx.tx(because=..., accept="never") as tx: tx.stage(pipe, mandate="settle", expires="P30D", renew_mandate=True)`, or call `pipe.preview()` / `pipe.submit()` and `pipe.bind_line(...).preview()` / `.submit()` (combining multiple drafts with `ChangeSetDraft.merge(...)`). Inspect bound Lines via `cruxible line list`.
- Import low-level `ChangeSetDraft` and `ProcedureSequence` from `cruxible_client.advanced` only for kits, shared capabilities, or custom DAGs; use `@derive` from `cruxible_provider_runtime` only for standalone non-`--pipeline` provider modules.

## 3. Govern, dispatch, and evolve

- Never approve your own proposal; an independent `reviewer` approves the exact candidate. Admit observations with `cx.admit_source_capture(...)`, backfill pre-Line arrivals with `cruxible line evaluate NAME --backfill`, and drain obligations with `cruxible line dispatch NAME` (or `--resolve OCC_ID --because TEXT`).
- Succeed via `cx.automation(name).succeed(procedure=..., carry_lines=True).preview()`, renew via `cx.line(name).renew_mandate(...).preview()`, and follow [copy-in](references/copy-in.md), [guarded edits](references/concurrent-edits.md), and [governance](references/governance-flow.md).
