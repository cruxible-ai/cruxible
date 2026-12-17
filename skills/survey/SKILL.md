---
name: survey
description: Assess a project that has no Cruxible instance or vocabulary yet, report what in it is worth holding as shared state, then set up the instance and a first small vocabulary. Use before create-state when starting without a kit.
---

# Survey a project

> Start with `cruxible orient`, `cruxible next`, and `.cruxible/floor/`. Write through the typed Python SDK (`cruxible python`, typed by `.cruxible/schema.py`). When you need exact syntax, grep the `Docs:` folder printed by `cruxible orient` with `rg` instead of dumping whole doc files.

A survey answers two questions before anything is written:

1. **What should later sessions read as accepted state instead of re-deriving?**
2. **How should that state stay aligned as code, data, or conditions move?**

Run `cruxible orient` first. If kinds and fields already exist, hand off to `create-state` or `automate-state`. If there is no instance yet, survey the repo first; `cruxible skills install --dry-run --json` reports `docs_dir` and `sdk_doc` before init.

## 1. Produce a short assessment

Read decision records, issue lists, config, and key docs. Keep state small and high-signal:

- Record hard-won conclusions, facts whose history matters, and facts other work depends on.
- Leave prose and source files in place; cite passages or link governed Documents instead. Apply [copy-in](references/copy-in.md).
- Name one typed Subject kind per domain entity with explicit fields for governed attributes (no generic JSON-blob fields), normative vs. observation roles, automation candidates (`automate-state`), and boundaries.
- If a published kit fits, recommend `adopt-kit` instead of inventing parallel types.

Keep pass 1 fast: ordinary fields cite file passages or sections; reserve capture-backed evidence for fields produced by a Procedure and Line.

## 2. Set up only after user agreement

- Initialize the workspace (with independent review when review matters) and author a small starter vocabulary. Grep `Docs:` or `SDK doc:` (`Defining a vocabulary`) for exact syntax.
- Seed a small linked starter set via `create-state` and `cruxible python` only if the user agrees.
- Follow [governance](references/governance-flow.md); never self-approve. Report the assessment, coordinate, or pending proposals, and hand automation candidates to `automate-state`.
