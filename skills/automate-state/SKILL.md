---
name: automate-state
description: Author or adapt Cruxible pipelines, Procedures, Lines, Triggers, Mandates and Runbooks.
---

# Automate state

> Start with `cruxible orient`, `cruxible next`, and `.cruxible/floor/`. Author through `cruxible python` (typed by `.cruxible/world.pyi`). For exact syntax, grep `Docs:` (`cruxible orient`) with `rg` instead of dumping files.

Procedures and Lines keep accepted state aligned with reality at zero LLM tokens, waking `cruxible next` only for review.

## 1. Inspect live state first

- Run `cruxible orient` and `cruxible next`, and check `.cruxible/floor/`.
- Grep `Docs:` (`lines-and-automation.md`) and `SDK doc:` (`python-sdk.md`) for the construct you need.

## 2. Primary path: declarative pipelines (`cx.pipeline`)

- Prefer `cx.pipeline(name, inputs=..., outputs=..., refusals=...)` over hand-authoring Contracts, CaptureContracts, Capabilities, and raw `ProcedureSpec` graphs. Anchor targets on `w.<kind>.emit(...)` (single target or atomic multi-target `outputs={...}`), declare inputs with `cx.file_input(...)`, `cx.source_input(...)` (workspace/snapshot/remote `SourceRegistration` or direct `capture<K>`), and `cx.state_input(...)` (Query/Claim baselines that update without rebuild or Mandate re-approval), and declare `refusals={...}` raised via `decline(...)` (surfaced as `GateOutcome` `review_required`).
- Run `pipe.preview()` (or `draft.preview()` on `ChangeSetDraft`) before `pipe.submit()`, publish a plain reducer with `cruxible provider publish FILE --pipeline NAME [--offline ...]` (or `pipe.publish_provider(FILE)`), and bind Line + Mandate + Trigger via `pipe.bind_line(...).preview()` / `.submit()`.
- Use low-level `cx.change_set(...)`, `ProcedureSequence`, and `@derive` only for kits, shared capabilities, or custom DAGs.

## 3. Govern, dispatch, and evolve

- Never approve your own proposal; an independent `reviewer` approves the exact candidate. Admit observations with `cx.admit_source_capture(...)`, backfill pre-Line arrivals with `cruxible line evaluate NAME --backfill`, and drain obligations with `cruxible line dispatch NAME` (or `--resolve OCC_ID --because TEXT`).
- Succeed via `cx.automation(name).succeed(procedure=..., carry_lines=True).preview()`, renew via `cx.line(name).renew_mandate(...).preview()`, and follow [copy-in](references/copy-in.md), [guarded edits](references/concurrent-edits.md), and [governance](references/governance-flow.md).
