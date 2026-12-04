---
name: review-state
description: Diagnose requested questions about Cruxible state, evidence, proposals or automation, and review exact candidates without implicitly changing state.
---

# Review state

> Primary path: `cruxible` CLI, typed Python SDK (`cruxible python`, `cruxible stub --out .cruxible/world.pyi`), and Workspace Floor (`.cruxible/floor/`); MCP is optional for MCP-only clients (compact read payloads). Install with `uv tool install cruxible` or `pip install cruxible`.

An instance describes its own vocabulary through `cruxible orient` (the
index), ClaimType descriptions (`cruxible get ClaimType:NAME`), named queries,
governed Documents linked by `guides`, and the Workspace Floor
(`.cruxible/floor/current/<kind>/INDEX` and `.cruxible/floor/ontology/`). Read
the part relevant to the user's question. A requested diagnosis does not imply
an audit of every kind or permission to repair the instance.

For "what changed recently?", read `.cruxible/floor/changes/INDEX` first: it
lists the last 25 accepted generations newest-first (`gen <seq>`, timestamp,
actor, human `kind/id#field` refs, and single-line rationale) so you never need
to scan `changes/*.json` or `manifest.json` (which is a `< 1 KB` root header
with per-file SHA-256 hashes split into `checksums.json`). Use `cruxible since`
for every changed member after a specific generation.

`next` reports attention and served repairs; `query` answers questions as
rows with verdict flags (emitting a 1-line `--where` / `--limit` filter hint
when truncated); `get` exposes a reference's summary, evidence, why, history,
and downstream dependents (`cruxible get kind/id#field --detail dependents`
lists downstream dependent Claims via `based_on` / `derived_from` without
manual graph crawling, and writes surface `WriteOutcome.blast_radius`).
Human-readable `kind/id#field` refs work across `get`, `next`, `query`,
`backlinks`, and floor cards/INDEX; default CLI, SDK, and MCP output prints
12-hex `CLM-` short handles (`--full-ids` when full 32-hex IDs are needed).
Evidence belongs to each Claim: `query KIND --claims` names the Claims behind
each cell, and `get kind/id#field --detail evidence` shows what one rests on.
To find every live Claim resting on a file or section, run
`cruxible backlinks --file PATH` (or source ID; covers whole-file, line-span,
anchor, snapshot, and section citations, paginated in O(limit)) or
`cruxible backlinks --section FILE#Heading/Path` (with live workspace drift).
Distinguish an explicit none from an unknown or unexamined value. A stored
Claim is not automatically supported, and a proposal is not accepted state.
Name the evidence and coordinate behind a conclusion. Before re-deriving one,
check whether an accepted Claim already answers the question; cite it instead
of recomputing, and use `next` to see what changed since.

Pair Subjects have immutable ends and facts of their own. Follow served
pair/backlink cursors; hidden counts do not disclose hidden members. Governed
Documents retain their own links and citations. A Runbook's retained runs
describe the definition each run used; its current preview describes the
head, not a historical execution.

An attestation records examination of an exact Claim version. It accepts the
same evidence choices as a write: because/own words, a section, a file
passage, a Capture or a contract. Supporting, contradicting and unsure have
different consequences. An attestation is a signed append, never proposal
approval; append one only when requested, with what was actually examined.
A judgment's `based_on` pins name the Claims it was made from; a requested
judgment over a live observation pins it as `--based-on kind/id#field`, and a
field holding several Claims refuses with each candidate `CLM-...` id.

Never approve your own proposal, even with auth off. A second agent (normally
a subagent) acting as its own principal (`reviewer`, from `init
--require-independent-approval` or `principal add`) reviews the exact
candidate digest and approves; with no second principal, set one up rather than
self-approve, and the person approves only if they asked to. A reviewer
subagent uses the CLI with the reviewer's settings (`cruxible context use
--principal reviewer` or `CRUXIBLE_PRINCIPAL_ID=reviewer`): subagents share the
parent's MCP servers. `proposal review` prints each proposed value change with the Captures it
cites and their text (an erased or unavailable body says so), then one block
per definition (a Line's bindings and parameters, a mandate's ClaimType table,
a Runbook's steps, a Trigger's schedule, a provider build's package and
each operation's effect, capability, Contracts and endpoints; a `--move`
proposal says which observation settle grants and Line enablements it keeps); `--json` emits a compact summary
(counts, candidate digest, governance, definitions, and blast-radius counts; expand with `--include-changes`, `--include-groups`, `--include-blast-radius`, or `--expand all`), and `--detail` prints every member. The [governance reference](references/governance-flow.md)
covers acceptance and changed candidates. Authorized repairs use
[guarded edits](references/concurrent-edits.md). Report findings with
references, evidence, repair and limits of what was checked; do not turn
diagnosis into an unrequested mutation.
