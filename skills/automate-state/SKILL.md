---
name: automate-state
description: Author or adapt requested Cruxible Procedures, Lines, Triggers, Mandates and Runbooks for repeatable work.
---

# Automate state

> Start with `cruxible orient`, `cruxible next`, and `.cruxible/floor/`. Author through the typed Python SDK (`cruxible python`, typed by `.cruxible/world.pyi`). When you need exact syntax, grep the `Docs:` folder printed by `cruxible orient` with `rg` instead of dumping whole doc files.

Procedures and Lines keep accepted state aligned with reality at zero LLM tokens so new Captures and observation Claims confirm standing beliefs or wake `cruxible next` for review.

## 1. Inspect live state first

- Run `cruxible orient` and `cruxible next`, and check `.cruxible/floor/`.
- Grep the `Docs:` folder (`lines-and-automation.md`) and the `SDK doc:` file only for the specific construct or syntax you need.

## 2. Design boundaries

- **Procedures** are deterministic graphs over accepted state and versioned capabilities (never concrete providers). Keep parsing, filtering, experiments, and scoring in pure Python `@derive` providers rather than large graphs; return rich reports as Captures and store only coarse durable facts as Claims.
- **Lines** bind capability slots to provider operations under a **Mandate** ceiling. Facts copied from sources may settle under an observation Mandate; judgments always need review.
- **Triggers** and **Runbooks** schedule and sequence work without widening authority.

## 3. Author, review, and roll out

- Author contracts, capabilities, Procedures, Lines, Mandates, and Triggers through the typed Python SDK (`cruxible python`), and package pure Python providers from the workspace. For a new provider, publish and register its build before submitting the Line that binds it.
- Kit automation templates are inert until tailored and independently reviewed. Never approve your own proposal; an independent `reviewer` principal inspects the exact candidate before approving.
- Preview before running, and grant observation settle and enable scheduled execution as separate deliberate steps.
- Follow the [copy-in rule](references/copy-in.md), [guarded edits](references/concurrent-edits.md), and [governance](references/governance-flow.md).
