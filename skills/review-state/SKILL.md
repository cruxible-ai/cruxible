---
name: review-state
description: Diagnose requested questions about Cruxible state, evidence, proposals or automation, and review exact candidates without implicitly changing state.
---

# Review state

> Start with `cruxible orient`, `cruxible next`, and `.cruxible/floor/`. For read or review scripts, use the typed Python SDK (`cruxible python`, typed by `.cruxible/schema.py`, with `cx.get(Model, id)`, `cx.list(Model)`, and read-only `cx.sql(...)`). When you need exact syntax, grep the `Docs:` folder printed by `cruxible orient` with `rg` instead of dumping whole doc files.

## 1. Read minimally and stay read-only

- Map the instance with `cruxible orient`, `cruxible next`, and `.cruxible/floor/` without turning diagnosis into unrequested writes.
- Query across Subjects or grep `.cruxible/floor/` instead of looping over individual items, then inspect specific items and their evidence or dependents in depth.
- Distinguish explicit `none`, `unknown`, `uncovered`, and `contested` verdicts. Name the evidence, coordinate, and limits of what you checked.

## 2. Attestations, drift, and stale dependencies

- Attestations record signed examination of an exact Claim version only when requested. They are never proposal approval.
- Attestations never rebind drifted citations and never refresh stale dependency pins; inspect what changed, then rebind, revise, or retire as appropriate.

## 3. Independent proposal review

- Never approve your own proposal, even with auth off. A separate session acting as `reviewer` inspects the candidate's value changes, citations, definitions, blast radius, and exact digest before approving.
- Follow [governance](references/governance-flow.md) for acceptance and stale candidates, and [guarded edits](references/concurrent-edits.md) for authorized repairs.
