---
name: review-state
description: Diagnose requested questions about Cruxible state, evidence, proposals or automation, and review exact candidates without implicitly changing state.
---

# Review state

> Primary path: `cruxible` CLI, typed Python SDK (`cruxible python`, `cruxible stub --out .cruxible/world.pyi`), Workspace Floor (`.cruxible/floor/`), and offline docs (`cruxible docs list|show|search`). MCP is optional for MCP-only clients.

## 1. Read minimally and stay read-only

Start from live state without turning diagnosis into unrequested writes:

- Map the instance with `cruxible orient` and `cruxible next`.
- Check recent changes in `.cruxible/floor/changes/INDEX` (last 25 generations newest-first) or `cruxible since`.
- Query across Subjects with `cruxible query KIND --where ... --limit ... --claims` (avoid per-Subject `get` loops; use `.cruxible/floor/current/<kind>/INDEX` for local grep).
- Inspect one item in depth with `cruxible get kind/id#field --detail evidence|why|history|dependents` (12-hex `CLM-` handles by default; `--full-ids` for 32-hex).
- Find reverse citations with `cruxible backlinks --file PATH` or `cruxible backlinks --section FILE#Heading/Path`.
- Check offline rules anytime with `cruxible docs show review-and-governance` or `cruxible docs show keeping-knowledge-current`.

Distinguish explicit `none`, `unknown`, `uncovered`, and `contested` verdicts. Name the evidence, coordinate, and limits of what you checked.

## 2. Attestations, drift, and stale dependencies

- **`claim attest`** (`cruxible claim attest CLAIM --support|--contradict|--unsure` with `--capture CAP-...` or `--because "..."`) records signed examination of an exact Claim version. Append one only when requested. It is never proposal approval.
- **`citation_drifted`:** `claim attest` never rebinds citations; use `cruxible rebind` (`cx.rebind(...)`), revise, or retire.
- **`claim_dependency_stale`:** `claim attest` never refreshes `based-on` pins; inspect the upstream change first (`cruxible get ... --detail dependents` / `why`), then revise and re-pin with `--based-on` or retire the Claim.

## 3. Independent proposal review

- Never approve your own proposal, even with auth off. A separate session acting as `reviewer` (`cruxible context use --principal reviewer` or `CRUXIBLE_PRINCIPAL_ID=reviewer`) reviews and approves the exact `candidate_digest`.
- Inspect candidates with `cruxible proposal review ID`. `--json` emits a compact summary by default (counts, `candidate_digest`, governance, definitions, and counts-only blast radius); pass `--include-changes`, `--include-groups`, `--include-blast-radius`, or `--expand all` when full detail is needed, and `--detail` for the ledger diff.

Follow [governance](references/governance-flow.md) for acceptance and stale candidates, and [guarded edits](references/concurrent-edits.md) for authorized repairs.
