---
name: review-state
description: Diagnose requested questions about Cruxible state, evidence, proposals or automation, and review exact candidates without implicitly changing state.
---

# Review state

> Start with `cruxible orient`, `cruxible next`, and `.cruxible/floor/` (`current/` facts, `ontology/{lines,procedures,mandates}/`). For review scripts, use `cruxible python` typed by `.cruxible/schema.py`. Filter `SDK doc:` / `Docs:` with `rg ... | head -40`; skip `advanced-sdk.md` and `cli-reference.md`.

## 1. Read minimally and stay read-only

- CLI `--json` is compact single-line by default (`--pretty` opt-in). `orient`, `next --json` (omits `repair.alternatives`; add `--verbose` only if needed), and `get REF --json` stay concise. Heavy outputs (`> 8 KiB`, `get --detail proof|full`, `inbox get`, decoded `capture read` bodies) auto-export to `.cruxible/inspect/` with a `< 1 KiB` receipt (`rg` the file, pass `--inline`, or `capture read --metadata-only`).
- Prefer one `cruxible python` script (`cx.list(Model | "kind", limit=...)` auto-paginates up to `5000`; `cx.run_source_captures(run_id)` reads bounded run provenance) or `cruxible query KIND --limit 5000` over many CLI calls. Use `cruxible get REF --detail evidence` on Subjects (Capture-grouped) or `ProcedureRun:<id>` instead of dumping full proofs. Distinguish `none`, `unknown`, `uncovered`, and `contested` verdicts, naming evidence, coordinate, and scope checked.
- In `next --json`, distinguish blocking health issues (`status["blocking"]`) from parked rows (`status["held"]`). `total_items` includes advisories such as approaching expiry.
- Attestations record signed examination of one Claim version only when asked; they never approve proposals, rebind drifted citations, or refresh stale pins.

## 2. Independent proposal review

- Never approve your own proposal, even with auth off. Cold trust-boundary changes (principals, providers, vocabulary, non-observation settle grants) always require review; state is not accepted until an acceptance receipt coordinate lands.
- If the instance lacks a reviewer, have an admin run `cruxible principal add reviewer --key-dir DIR --signer-key OWNER_KEY --mode graph_write` once before enabling independent approval. Keep DIR outside the workspace and daemon state root. The owner keeps OWNER_KEY.
- Submit with `accept="never"`. Give each fresh reviewer only the reviewer settings, proposal ID and exact `candidate_digest`. Use `--signer-id reviewer` and `--candidate-digest DIGEST` when approving. Use `--hold` for changes marked `[ADMIN REQUIRED]` so an admin can activate them.
- **Evidence first.** Automated and second reviewers should add `--evidence-only` when available. Check each factual claim against cited primary evidence, inspect the diff and trace the blast radius before reading the author’s rationale. Resolve gaps before cosigning.
- Inspect via `cruxible proposal review ID --json --include-changes` (pages 50 value changes / 20 definitions; raise `--changes-limit` up to 200, page with `--changes-from`/`--definitions-from`, add `--include-blast-radius` when nonzero). Repeated citations hoist to `citations` (`citation_refs`) and repeated excerpts (`>= 40` chars) to `cited_texts` (`text_ref`). Verify values, primary sources, definitions, blast radius, and exact `candidate_digest`, then sign and approve that digest; stale candidates require author readmission and fresh review.
