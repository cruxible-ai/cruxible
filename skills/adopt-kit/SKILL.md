---
name: adopt-kit
description: Start from a Cruxible kit, install or upgrade it, and tailor its automation template when the user wants a starting domain model.
---

# Start from a kit

> Start with `cruxible orient`, `cruxible next`, and `.cruxible/floor/`. Author through the typed Python SDK (`cruxible python`, typed by `.cruxible/world.pyi`). When you need exact syntax, grep the `Docs:` folder printed by `cruxible orient` with `rg` instead of dumping whole doc files.

A kit is a starting seed of vocabulary, queries, Procedures, provider packages, guidance Documents, and an inert automation template; Claims, principals, and local automation belong to the instance.

## 1. Inspect before adding

- Run `cruxible orient` and check `.cruxible/floor/` and existing guidance Documents before adding parallel types.
- Grep the `Docs:` folder (`kits.md`) when you need exact kit install or upgrade syntax.

## 2. Preview, install, and upgrade

- Preview kit adds and upgrades before committing so local edits and dependents are handled deliberately.
- Installed kit definitions can be edited locally like any definition; keep or replace each local edit explicitly on upgrade.

## 3. Tailor and run kit automation

- A kit's automation template is inert until tailored (sources, names, timing, and bounded Mandate limits) and independently reviewed.
- Obtain independent `reviewer` approval; never self-approve.
- Preview before running, and enable scheduled execution separately. Facts settle under observation Mandates; judgments always need review.
- Follow the [copy-in rule](references/copy-in.md), [guarded edits](references/concurrent-edits.md), and [governance](references/governance-flow.md).
