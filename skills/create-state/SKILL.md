---
name: create-state
description: Define or extend Cruxible vocabulary and evidence-backed values for a user's domain, including preparing data that needs to become shared state.
---

# Create state

> Start with `cruxible orient`, `cruxible next`, and `.cruxible/floor/`. Write through the typed Python SDK (`cruxible python`, typed by `.cruxible/schema.py`). When you need exact syntax, grep `python-sdk.md` or `Docs:` printed by `cruxible orient` with `rg ... | head -40` and skip `advanced-sdk.md` / `cli-reference.md` unless needed.

## 1. Inspect live state before writing

- Run `cruxible orient` and `cruxible next`, and inspect `.cruxible/floor/` and `.cruxible/schema.py`.
- Never guess kinds, fields, or enum values from memory. Reuse accepted Claims instead of re-deriving settled facts.

## 2. Decide what belongs in state

- Apply [copy-in](references/copy-in.md) and [data readiness](references/data-readiness.md) before copying external data into Claims.
- Keep prose in workspace Markdown or linked notes; keep typed Claims small and durable.
- Register files or snapshots as governed sources rather than duplicating raw material.

## 3. Write atomically through the typed Python SDK

- Prefer `cruxible python` with `Subject` classes (`.cruxible/schema.py` or inline), `cx.tx(because=...)` (`schema`, `put`, `update`, `rebind`, `repin`, `retire`, `note`, `stage`), and `cite(...)` for atomic writes (keep `because=` single-line and `<= 280` chars).
- For new kinds or fields, grep the `SDK doc:` file from `cruxible orient` for `Defining a vocabulary`.
- Dry-run first, confirm verdicts are supported and inspect blast radius, then commit.

## 4. Provenance, drift, and governance

- **Primary sources, not summaries:** on both initial `tx.put` and later `tx.update` status revisions, cite the **primary authoritative source** (source code lines, raw incoming feed/packet file, or complete scan Capture), never only an audit/summary note you authored yourself.
- **External vs. workspace `cite()`:** pass read-only external files directly as `cite("/abs/path/to/file")` (or `cruxible source ingest /abs/path`) to snapshot them into CAS without copying or renaming them into the workspace. Workspace paths (`"dir/f.py:10-20"`, bare `"dir/f.json"`, or `whole=True`) stay live `WorkspaceSourceSpec` citations preserving repo-relative paths; pass `snapshot=True` only when you explicitly want a detached CAS snapshot. Never place cited files under protected `.cruxible/`.
- **Positive vs. negative Claims:** cite exact passages or sections for positive observations and rulings. For negative Claims ("no matches in `src/`"), cite a complete scan Capture; an unrun or incomplete scan is `unknown`.
- **Dependencies and drift:** pin judgments to the upstream Claims they rest on so edits wake only affected dependents in `cruxible next`. Inspect drifted citations before rebinding, revising, or retiring; inspect changed dependencies before revising and re-pinning or retiring.
- **Attestations:** record signed examination or contradiction only when requested. Attestations never rebind drifted citations or refresh dependency pins.
- Follow [guarded edits](references/concurrent-edits.md) and [governance](references/governance-flow.md). Never self-approve; an independent `reviewer` reviews and approves. Hand repeatable automation to `automate-state`.
