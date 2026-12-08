---
name: review-state
description: Diagnose requested questions about Cruxible state, evidence, proposals or automation, and review exact candidates without implicitly changing state.
---

# Review state

> Start with `cruxible orient`, `cruxible next`, and `.cruxible/floor/`. For read or review scripts, use `cruxible python` typed by `.cruxible/schema.py` (`cx.get(Model, id)`, `cx.list(Model)`). Grep `python-sdk.md` or `Docs:` only when needed (`rg ... | head -40`; skip `advanced-sdk.md` and `cli-reference.md` unless needed).

## 1. Read minimally, inline, and stay read-only

- Accepted state and `.cruxible/floor/` are the durable memory; avoid parallel session logs or re-reading old one-off write scripts.
- Map the instance with `cruxible orient`, `cruxible next --json` (compact single-line output omitting `repair.alternatives`; add `--verbose` only when full alternatives are needed), and `.cruxible/floor/` without turning diagnosis into unrequested writes.
- Filter JSON inline instead of redirecting to temp files and parsing in a second turn. Prefer one `cruxible python` review script or `cruxible query KIND --limit 5000` / `--all` over 15 to 35 separate CLI calls.
- Distinguish explicit `none`, `unknown`, `uncovered`, and `contested` verdicts. Name the evidence, coordinate, and limits of what you checked.

## 2. Attestations, drift, and stale dependencies

- Attestations record signed examination of an exact Claim version only when requested. They are never proposal approval.
- Attestations never rebind drifted citations and never refresh stale dependency pins; inspect what changed, then rebind, revise, or retire as appropriate. On compare-and-set or stale-coordinate refusals during authorized repairs, re-read the new head and reconcile instead of dropping guards or retrying blindly.

## 3. Independent proposal review

- Never approve your own proposal, even with daemon auth off or local policy allowing self-approval. Cold trust-boundary changes (principals, provider publishes, vocabulary, settle grants beyond observations) always need review; a proposal is not accepted state until its acceptance receipt coordinate lands.
- Register the `reviewer` principal once (`cruxible principal add reviewer --key-dir <DIR>`) and commit the proposal (`accept="never"`) **before** spawning the reviewer. Pass `--signer-id reviewer` / signer key path (or signer env vars), the proposal ID, and the exact `candidate_digest`. On the writer side, trust `tx.receipt` instead of dumping full `proposal review` before handoff, and wait once on the reviewer instead of polling `cruxible proposal list`.
- Spawn a fresh ephemeral reviewer per batched proposal so context stays bounded. Inspect candidates with `cruxible proposal review ID --json --include-changes` (default page size is `50` value changes and `20` definitions; raise with `--changes-limit N` up to `200`, or run a single `cruxible python` script). Repeated identical citations are hoisted to `citations` (referenced by `citation_refs`) and repeated excerpt text (`>= 40` chars) across distinct `CAP-` handles is hoisted to `cited_texts` (`text_ref`) while preserving per-Claim `CAP-` handles.
- Page remaining items with `--changes-from N` and `--definitions-from N`, add `--include-blast-radius` when blast-radius counts are nonzero, verify values, primary-source citations, definitions, affected identities, and exact `candidate_digest`, then sign and approve that exact digest. A changed or stale candidate needs fresh review; only its author readmits a stale proposal, and old approvals never transfer.
