---
name: create-state
description: Define or extend Cruxible vocabulary and evidence-backed values for a user's domain, including preparing data that needs to become shared state.
---

# Create state

> Primary path: `cruxible` CLI, typed Python SDK (`cruxible python`, `cruxible stub --out .cruxible/world.pyi`), Workspace Floor (`.cruxible/floor/`), and offline docs (`cruxible docs list|show|search`). MCP is optional for MCP-only clients.

## 1. Introspect live state before writing

Do not guess kinds, fields, or enum values from memory:

- Run `cruxible orient`, `cruxible next`, and `cruxible get ClaimType:NAME` (or `cx.world().describe()` in Python).
- Browse `.cruxible/floor/current/<kind>/INDEX` and `.cruxible/floor/changes/INDEX` (last 25 accepted generations newest-first).
- Address single-live-Claim slots as `kind/id#field` (or 12-hex `CLM-` handles; `--full-ids` for 32-hex). Reuse accepted Claims instead of re-deriving settled facts.
- Use offline docs for syntax and rules: `cruxible docs show evolving-your-vocabulary`, `cruxible docs show documents-and-notes`, `cruxible docs show evidence-and-admission`, or `cruxible docs search <query>`.

## 2. Vocabulary, sources, and boundaries

- Evolve kinds and fields in `.cruxible/vocabulary.yaml` (`cruxible vocabulary export|plan|apply`); omitted entries stay untouched.
- Apply the [copy-in rule](references/copy-in.md) and [data readiness](references/data-readiness.md) before copying external data into Claims. Keep reasoning in Markdown sections/notes linked to Subjects or cited as evidence.
- Manage governed sources in the ledger with `cruxible source add PATH...` (workspace/remote) and `cruxible source ingest PATH` (CAS-backed snapshots up to 16 MiB); `.cruxible/files.yaml` is an optional declarative view (`cruxible source export|plan|apply`).

## 3. Write atomically with the typed Python SDK

Use `cruxible python` with `cx.world()` for multi-change writes, Subject creation (`w.<kind>.define(...)`), and same-write Note linking (`w.note(..., about=[draft])`). Check scripts against the instance vocabulary with `cruxible python --check script.py` (and refresh `.cruxible/world.pyi` via `cruxible stub --out .cruxible/world.pyi`):

```python
from typing import TYPE_CHECKING, cast

from cruxible_client import Cruxible, FileEvidence

if TYPE_CHECKING:
    from world import World  # refresh with `cruxible stub --out .cruxible/world.pyi`

with Cruxible.connect() as cx:
    w = cast("World", cx.world())
    item = w.app.decision.define(slug="primary-db").set(
        ruling="PostgreSQL 16",
        evidence=FileEvidence(file="docs/ARCHITECTURE.md#PostgreSQL 16"),
    )
    note = w.note(
        "docs/decisions.md",
        heading="primary-db rationale",
        under=("Decisions",),
        text="Chosen for concurrent writers and transactional durability.",
        about=[item],
    )
    print(w.write(item, note, because="Record primary-db decision and note", dry_run=True))
```

Dry-run first (`dry_run=True`), verify verdicts are `supported`, inspect `WriteOutcome.blast_radius`, then commit. For shell-only single writes, use `cruxible set|add|retire|write`.

## 4. Provenance, drift, and attestations

- **Positive vs. negative Claims:** cite exact bytes (`FileEvidence`, `SectionEvidence`, or `cx.section(...)`) for positive observations and rulings. For negative Claims ("no matches in `src/`"), cite a complete scan Capture (`matches: []`); an incomplete or unrun scan is `unknown`.
- **Impact checks:** run `cruxible backlinks --file PATH` (or `--section FILE#Heading/Path`) before editing cited files, and `cruxible get kind/id#field --detail dependents` before revising foundational Claims.
- **Drifted citations (`citation_drifted`):** inspect the updated passage, then clear drift with `cruxible rebind` (`cx.rebind(...)`), revise the Claim, or retire it.
- **Stale dependencies (`claim_dependency_stale`):** pin judgments with `--based-on` (`based_on=[draft.pin("field")]`). When an upstream Claim changes, inspect the upstream change first (`cruxible get ... --detail dependents` / `why`), then revise and re-pin with `--based-on` (or `--clear-based-on`) or retire the Claim.
- **Attestations (`claim attest`):** use `cruxible claim attest CLAIM --contradict --capture CAP-...` (or `--support` / `--unsure` / `--because`) ONLY to record signed examination or contradiction. `claim attest` never rebinds drifted citations and never refreshes `based-on` pins.

Follow [guarded edits](references/concurrent-edits.md) and [governance](references/governance-flow.md); never self-approve (`reviewer` principal approves). Report accepted references and coordinate, or pending proposals. Hand live reality checks to `automate-state`.
