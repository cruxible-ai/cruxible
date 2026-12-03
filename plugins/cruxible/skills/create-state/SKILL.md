---
name: create-state
description: Define or extend Cruxible vocabulary and evidence-backed values for a user's domain, including preparing data that needs to become shared state.
---

# Create state

> Primary path: `cruxible` CLI, typed Python SDK (`cruxible python`, `cruxible stub --out .cruxible/world.pyi`), and Workspace Floor (`.cruxible/floor/`); MCP is optional for MCP-only clients (compact read payloads). Install with `uv tool install cruxible` or `pip install cruxible`.

Cruxible holds typed Claims about Subjects, with evidence and accepted history.
Begin with `cruxible orient` for the small index (`cruxible get
ClaimType:NAME` gives a field's description), or browse the Workspace Floor
(`.cruxible/floor/current/<kind>/INDEX` for compact kind tables and
`.cruxible/floor/changes/INDEX` for the last 25 accepted generations newest-first
instead of scanning `changes/*.json` or `manifest.json`, whose per-file hashes
live in `checksums.json`). Existing named queries and governed Documents may
already describe the needed state. An available kit can supply vocabulary;
`adopt-kit` handles its installation. Before re-deriving a conclusion, check
whether an accepted Claim already answers it; cite that Claim instead of
recomputing, and check `next` for what changed since it was accepted.
Single-live-Claim slots accept human-readable `kind/id#field` refs everywhere
(`get`, `next`, `query`, `backlinks`, and floor cards/INDEX); default CLI, SDK,
and MCP output prints 12-hex `CLM-` handles (`--full-ids` when full 32-hex IDs
are needed). Truncated `cruxible query` output prints a 1-line filter hint
(`--where` / `--limit`) so you narrow rather than paging blindly.

A ClaimType says what a Claim means: its applicable Subject kinds, value
type, cardinality, role and evidence rules. Its description explains that
meaning, not a recipe for an agent's work. Keys identify the same thing across
observations. A relationship with its own facts can be a pair Subject keyed
by Subject-valued ends; those ends are immutable. Prefer existing kinds and
fields when they express the intended meaning.

The instance's kinds and fields are stated in one file,
`.cruxible/vocabulary.yaml`: `cruxible vocabulary export` writes it from
accepted state, `plan` shows what an edit would change (including the Claims
an enum mapping moves) and `apply` submits it as one change set. A kind or
field the file leaves out is untouched. `next` says when the file is behind
accepted state. Kit vocabulary is a starting point, not a fixed schema: revise
it like any definition (allow more enum values, add a field, split a
category); new vocabulary goes where it fits, in a local namespace or beside
the kit's own types. A kit upgrade names your local edits and replaces them
unless you keep them. The bundled
[vocabulary reference](references/evolving-your-vocabulary.md) covers the
file's format, its value types and what each kind of change costs.

Apply the [copy-in rule](references/copy-in.md) before turning source
material into Claims. A governed Document can point to a source instead.
Documents have `about` and `guides` links and backlinks; prose and its citations
can remain evidence without becoming a mirrored database; see the bundled
[documents reference](references/documents-and-notes.md). When copying is
justified, the [data-readiness reference](references/data-readiness.md)
helps resolve grain, identifiers and joins without requiring a profiling
project for every input.

Kinds and fields use the vocabulary file; other definitions use authoring;
values use the typed `World` SDK (`cruxible python`, with `Cruxible.connect()`,
`w = cx.world()`, `w.<kind>.where(...).select(...).run().rows` to read many
Subjects in one call instead of per-Subject loops, `w.<kind>.define(...)`,
`subject.edit()`, `w.write(...)`, and `cruxible python --check` against its
cached per-instance stub, or write `.cruxible/world.pyi` for editors with
`cruxible stub --out .cruxible/world.pyi`), or `set`, `retire`, and
`write` on CLI (and optional MCP for MCP-only clients; `cx.changes(because=...)`
for untyped batches). A write can create the Subjects it is about in the same
change set: `w.<kind>.define(...)` returns a typed draft usable directly as a
sibling edge value or in `based_on=[draft.pin("field")]` (on CLI/MCP, a `create`
change whose `key` is the kind's one key value or `{field: value}`). File
passages, sections, snapshots, Captures, contracts and the writer's own words
provide evidence through the supported write surface.

Governed sources live in the ledger (`cruxible source ...`), not primarily in
`.cruxible/files.yaml`: a citing write registers a workspace file automatically,
or register proactively with `cruxible source add PATH [PATH ...]` (atomic
multi-path batch registration with auto-derived IDs; pass `--id ID PATH` for an
explicit source ID, or `--id ID --uri URL --provider NAME` for a remote source). For
external local files (UTF-8 or binary, up to 16 MiB), upload CAS-backed
immutable snapshots with `cruxible source ingest PATH` (`--replace` advances a
named slot and triggers incremental `citation_drifted`) or cite inline via
`--evidence-snapshot` / `cx.snapshot(...)`. Manage the registry with
`cruxible source list|show|remove|export|plan|apply` (`.cruxible/files.yaml` is
an optional Git-tracked declarative view; `cruxible source apply` migrates
legacy `files.yaml` catalogs).

A quoted code line (`--evidence-file PATH#TEXT`) or 1-indexed line range
(`--evidence-file PATH:LINE` / `PATH:START-END`, SDK
`FileEvidence(file=PATH, lines=(START, END))`, MCP `{"kind": "file", "file":
PATH, "lines": [START, END]}`) anchors to those exact bytes (must be unique in
the file; capped at 200 lines / 16 KiB) and detects edits inside that passage
without drifting on line shifts above it. Before editing a cited file, check
`cruxible backlinks --file PATH` (or source ID) for every live Claim citing it
across whole-file, line-span, anchor, snapshot, and section citations (paginated,
O(limit)), or `cruxible backlinks --section FILE#Heading/Path` for section
citations with live workspace drift. Use `FileEvidence` or
`SectionEvidence` for a positive observation, configuration value, or
documented ruling. For “no matches in `src/`” or “unreachable,” cite a complete
search or analyzer Capture with the scope, query or tool, and `matches: []`.
Verified absence is limited to the declared coverage. If the scan never ran
or was incomplete, the answer is `unknown`. Rerun the scan and attach a new
matching Capture with `cruxible claim attest CLAIM --contradict --capture CAP-…`
to bring the Claim back in `cruxible next`. A new uncited file leaves old
passages intact, and changes beyond passages and scanned scopes can go
unnoticed.

Evidence belongs to each Claim. A decision and the values that rest on its
reasoning (its date included)
cite the section written in the same change:
`cx.section(FILE, heading=..., body=..., under=(...))` as `evidence=`, or CLI
`--section FILE#Heading --section-body TEXT`. `cruxible section
FILE#Heading/Path` reads one section a `get` card or note points to. Preserve
verdict flags instead of treating every stored value as supported.

A normative belief or judgment (a hypothesis, baseline, or triage verdict) made
from observed values pins them with `--based-on` (SDK and write files
`based_on`): a `kind/id#field` ref, 12-hex `CLM-...` handle, or
`draft.pin("field")` in the same write. Before revising a foundational Claim,
inspect downstream dependent Claims (`based_on` / `derived_from`) with
`cruxible get kind/id#field --detail dependents` (and check
`WriteOutcome.blast_radius` on writes) instead of crawling the graph manually.
Revising a pinned Claim leaves the judgment standing and `next` lists it as
`claim_dependency_stale` until review and attestation harden a new verdict or
retire the old one.

Use [guarded edits](references/concurrent-edits.md) and
[governance](references/governance-flow.md) for shared or reviewed
changes; `cruxible init --require-independent-approval` alone creates the
`reviewer` principal and its key. Report the accepted references and
coordinate, or the specific proposal still awaiting acceptance. When a field
should stay aligned with live reality (external APIs, experiments, test runs,
analyzers, or custom models), move to `automate-state` to wire a Procedure and
Line.
