---
name: adopt-kit
description: Start from a Cruxible kit, install or upgrade it, and tailor its automation template when the user wants a starting domain model.
---

# Start from a kit

> Primary path: `cruxible` CLI, typed Python SDK (`cruxible python`, `cruxible stub --out .cruxible/world.pyi`), and Workspace Floor (`.cruxible/floor/`); MCP is optional for MCP-only clients (compact read payloads). Install with `uv tool install cruxible` or `pip install cruxible`.

A kit is a starting point, not a schema to adopt: a seed of vocabulary,
queries, Procedures with their provider packages, guidance Documents,
reference pages and an automation template. Claims, principals, approval policy and local automation
belong to the instance, which is the user's to grow. Read `cruxible orient`,
`cruxible kit status`, and `.cruxible/floor/current/<kind>/INDEX` (plus
`.cruxible/floor/changes/INDEX` for recent accepted changes) to see what
exists; after installing a kit, floor delivery refreshes `.cruxible/world.pyi`
(or run `cruxible stub --out .cruxible/world.pyi`) so Python SDK scripts type-check against the new
vocabulary. ClaimType descriptions explain each field's meaning; governed
Documents linked by `guides` carry domain guidance. Build on those meanings
rather than adding a parallel model.

A registry version names a release; its digest identifies the bytes. `cruxible
kit pull NAME:VERSION --out DIRECTORY` fetches and verifies without installing.
`cruxible kit add REFERENCE` previews the change. Its guarded commit uses
`--commit --at OID` with the preview's coordinate. Provider installation
needs admin authority. A commit can land as several changes (one registration
per missing provider, then definitions); a blocked or awaiting-providers
result means earlier changes may be accepted but the definitions are not. A
kit can require another kit (`requires`), usually the base kit every instance
starts with; a missing requirement refuses with the command that adds it.
Report its served repair.

The manifest's `automation_template` names inert local automation, not an
assumed examples path. The `kit add` result carries its text
(`automation_template_content`) whether the kit came from a directory or a
registry: write it to a file in the workspace, tailor it and submit that file.
Tailoring it is the normal path: adjust its sources,
names, timing and grants, then submit and obtain review and approval from a
separate agent session (its own principal); after acceptance, inspect
`cruxible runbook preview <start>` and run `cruxible runbook run <start>` when
authorized. A review stop leaves a proposal, not permission to approve it
yourself. Enabling scheduled Lines is separate consent: `cruxible line enable
--runbook <start>` enables every Line the Runbook runs, one receipt line each.
A template mandate's span `expires` (`"90d"`) counts from submission, so it
needs no hand-edited dates. Facts copied from
sources settle under a Line's Mandate; judgments always need review.

Installed kit definitions, Procedures and guidance Documents included, can be
revised locally like any definition; new vocabulary can also go in a local
namespace. An upgrade preview names your local edits and dependent
definitions; the release's version replaces an edit unless you keep it. Keep or retire each one deliberately.

The bundled [kits reference](references/kits.md) explains manifests, releases,
upgrades and kit automation. For proposal handling read
[governance](references/governance-flow.md); for guarded edits read
[concurrent edits](references/concurrent-edits.md). Kit adoption
does not itself justify copying external data: apply the
[copy-in rule](references/copy-in.md).
