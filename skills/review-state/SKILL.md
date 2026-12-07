---
name: review-state
description: Diagnose requested questions about Cruxible state, evidence, proposals or automation, and review exact candidates without implicitly changing state.
---

# Review state

> Start with `cruxible orient`, `cruxible next`, and `.cruxible/floor/`. For read or review scripts, use the typed Python SDK (`cruxible python`, typed by `.cruxible/schema.py`, with `cx.get(Model, id)` and `cx.list(Model)`). When you need exact syntax, grep `python-sdk.md` or `Docs:` printed by `cruxible orient` with `rg ... | head -40` and skip `advanced-sdk.md` / `cli-reference.md` unless needed.

## 1. Read minimally and stay read-only

- Map the instance with `cruxible orient`, `cruxible next`, and `.cruxible/floor/` without turning diagnosis into unrequested writes.
- Query across Subjects or grep `.cruxible/floor/` instead of looping over individual items, then inspect specific items and their evidence or dependents in depth.
- Distinguish explicit `none`, `unknown`, `uncovered`, and `contested` verdicts. Name the evidence, coordinate, and limits of what you checked.

## 2. Attestations, drift, and stale dependencies

- Attestations record signed examination of an exact Claim version only when requested. They are never proposal approval.
- Attestations never rebind drifted citations and never refresh stale dependency pins; inspect what changed, then rebind, revise, or retire as appropriate.

## 3. Independent proposal review

- Never approve your own proposal, even with auth off. Register a second principal once with `cruxible principal add reviewer --key-dir <DIR>` (list via `cruxible principal list`), list pending items with `cruxible proposal list` (defaults to open; pass `--all` for settled history), and spawn a fresh ephemeral reviewer per batched proposal rather than reusing one long-lived reviewer across sessions so context stays small and bounded.
- Inspect proposals with `cruxible proposal review ID --json --include-changes` (compact summary plus one bounded page of up to 10 value changes and 20 definitions; avoid `--detail --json` on large batched proposals unless full expanded records are needed). On larger proposals, page through remaining items with `--changes-from N` and `--definitions-from N`, and add `--include-blast-radius` when blast-radius counts are nonzero, verifying value changes, citations, definitions, affected identities, and exact digest before approving.
- Follow [governance](references/governance-flow.md) for acceptance and stale candidates, and [guarded edits](references/concurrent-edits.md) for authorized repairs.
