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

## 2. Primary path: `@cx.gate` and declarative pipelines

- Prefer `@cx.gate(...)` + `NeedsReview` inside `with cx.tx(...) as tx: tx.gate(fn, mandate="settle", renew_mandate=True)` for deterministic single-proposal registration and succession, or `cx.pipeline(name, inputs=..., outputs=..., refusals=...)` anchored on `Model.emit(cx, ...)` / `cx.target(...)` (reducers may emit `list[T]` directly for `cardinality="many"` fields). Declare inputs with `cx.file_input(...)`, `cx.source_input(...)`, and `cx.state_input(...)`, and declare refusals via `NeedsReview` (SDK) or `decline(...)` (`from cruxible_provider_runtime import decline`, producing `GateOutcome` `review_required`).
- Run `pipe.preview()` before `pipe.submit()`, publish reducers with `cruxible provider publish FILE --pipeline NAME --yes --json [--offline ...]` (or `pipe.publish_provider(FILE)`), and bind Line + Mandate + Trigger via `pipe.bind_line(...).preview()` / `.submit()`. Combine multiple `bind_line` drafts into one proposal with `ChangeSetDraft.merge(...)`.
- Import low-level `ChangeSetDraft` and `ProcedureSequence` from `cruxible_client.advanced` only for kits, shared capabilities, or custom DAGs; import `@derive` and `decline` from `cruxible_provider_runtime` inside provider modules.

## 3. Govern, dispatch, and evolve

- Never approve your own proposal; an independent `reviewer` approves the exact candidate. Admit observations with `cx.admit_source_capture(...)`, backfill pre-Line arrivals with `cruxible line evaluate NAME --backfill`, and drain obligations with `cruxible line dispatch NAME` (or `--resolve OCC_ID --because TEXT`).
- Succeed via `cx.automation(name).succeed(procedure=..., carry_lines=True).preview()`, renew via `cx.line(name).renew_mandate(...).preview()`, and follow [copy-in](references/copy-in.md), [guarded edits](references/concurrent-edits.md), and [governance](references/governance-flow.md).
