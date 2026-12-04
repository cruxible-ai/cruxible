---
name: adopt-kit
description: Start from a Cruxible kit, install or upgrade it, and tailor its automation template when the user wants a starting domain model.
---

# Start from a kit

> Primary path: `cruxible` CLI, typed Python SDK (`cruxible python`, `cruxible stub --out .cruxible/world.pyi`), Workspace Floor (`.cruxible/floor/`), and offline docs (`cruxible docs list|show|search`). MCP is optional for MCP-only clients.

A kit is a starting seed of vocabulary, queries, Procedures, provider packages, guidance Documents, and an inert automation template; Claims, principals, and local automation belong to the instance.

## 1. Inspect before adding

- Run `cruxible orient`, `cruxible kit status`, and check `.cruxible/floor/current/<kind>/INDEX`.
- Consult `cruxible docs show kits` offline for manifest, upgrade, and recipe details.
- Check ClaimType descriptions (`cruxible get ClaimType:NAME`) and `guides` Documents before adding parallel types.

## 2. Preview, install, and upgrade

- `cruxible kit pull NAME:VERSION --out DIR` fetches and verifies without installing.
- `cruxible kit add REF` previews the change; commit with `--commit --at OID` using the preview coordinate (provider installs require admin). Refresh `.cruxible/world.pyi` via `cruxible stub --out .cruxible/world.pyi` after landing.
- Installed kit definitions can be edited locally like any definition; an upgrade preview lists local edits and dependents so you keep or replace each deliberately.

## 3. Tailor and run kit automation

- A kit's `automation_template` is inert. Write `automation_template_content` (or use `cruxible kit adopt`), tailor sources, names, timing, and span-based `expires` mandates, and submit.
- Obtain independent `reviewer` approval (`cruxible proposal review ID`, then `approve`); never self-approve.
- Preview (`cruxible runbook preview <start>`), run (`cruxible runbook run <start>`), and enable scheduled Lines separately (`cruxible line enable --runbook <start>`). Facts settle under Mandates; judgments always need review.

Follow the [copy-in rule](references/copy-in.md), [guarded edits](references/concurrent-edits.md), and [governance](references/governance-flow.md).
