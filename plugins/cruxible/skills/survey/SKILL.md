---
name: survey
description: Assess a project that has no Cruxible instance or vocabulary yet, report what in it is worth holding as shared state, then set up the instance and a first small vocabulary. Use before create-state when starting without a kit.
---

# Survey a project

> Primary path: `cruxible` CLI, typed Python SDK (`cruxible python`, `cruxible stub --out .cruxible/world.pyi`), Workspace Floor (`.cruxible/floor/`), and offline docs (`cruxible docs list|show|search`). MCP is optional for MCP-only clients.

A survey answers two questions before anything is written:

1. **What should later sessions read as accepted state instead of working out again?**
2. **How should that state stay aligned with reality as code, data, or external conditions move?**

Run `cruxible orient` first. If kinds and fields already exist, hand off to `create-state` (for values and vocabulary edits) or `automate-state` (for Procedures and Lines).

## 1. Produce a short assessment

Read the project's decision records, issue lists, configuration, and key docs. Keep state small and high-signal:

- Record conclusions that took work to reach, changing facts whose history matters, and facts other work depends on.
- Leave prose and source files where they live; cite passages or link governed Documents instead. Apply the [copy-in rule](references/copy-in.md).
- Name starter kinds and fields, normative vs. observation roles, Gear 2 automation candidates (`automate-state`), and explicit boundaries.
- If a published kit already models the domain (`project-state`, `security`, `iot-fleet`), recommend `adopt-kit` (`cruxible kit add REF` previews without writing).

Keep pass 1 fast: ordinary fields cite file passages or sections; reserve `evidence_requirement: captured` for fields backed by an actual Procedure and Line.

## 2. Set up after user agreement

- Initialize: `cruxible init` (single owner) or `cruxible init --require-independent-approval` (creates independent `reviewer` principal for cosign; recommended when review matters).
- Author the starter vocabulary in `.cruxible/vocabulary.yaml` (`cruxible vocabulary export`, edit, `plan`, `apply`). Check syntax and migration costs offline with `cruxible docs show evolving-your-vocabulary`.
- Refresh editor types with `cruxible stub --out .cruxible/world.pyi` and inspect live kinds with `cx.world().describe()`.

## 3. Optional seed pass (only if the user agrees)

Seed 5-10 real, linked starter Subjects via `create-state` using `cruxible python --check` and `w.write(...)`:

- Cite exact bytes (`FileEvidence`, `SectionEvidence`, or `cx.section(...)`) for positive observations and rulings; for negative Claims ("no matches"), cite a complete scan Capture (`matches: []`) or leave `unknown`.
- Pin dependent beliefs with `based_on` (`draft.pin("field")`) so upstream revisions wake only dependent Claims as `claim_dependency_stale`.
- Register workspace files proactively with `cruxible source add PATH...` or ingest external snapshots with `cruxible source ingest PATH`.

Follow [governance](references/governance-flow.md); never self-approve proposals. Report the agreed assessment, accepted references and coordinate, or pending proposals. Point the user to `cruxible console`, `cruxible backlinks`, and `cruxible next`, then hand reality-alignment candidates to `automate-state`.
