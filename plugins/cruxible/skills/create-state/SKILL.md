---
name: create-state
description: Define or extend Cruxible vocabulary and evidence-backed values for a user's domain, including preparing data that needs to become shared state.
---

# Create state

> Start with `cruxible orient`, `cruxible next`, and `.cruxible/floor/` (`current/` facts, `ontology/` schema/automation cards). Write via `cruxible python` typed by `.cruxible/schema.py` (`*Patch`/`*Row` in `.cruxible/schema_types.py`). Filter `SDK doc:` with `rg ... | head -40`; skip `advanced-sdk.md` and `cli-reference.md`.

## 1. Read state and prepare data

- Accepted state and `.cruxible/floor/` are durable memory; skip parallel session logs and never guess kinds, fields, or enums. CLI `--json` is compact single-line by default; heavy reads (`> 8 KiB` or `capture read`) auto-export to `.cruxible/inspect/` (`rg` the file or pass `--inline`).
- Point to source material unless drift detection, history, cross-source joins, or ephemeral sources require copying. Keep prose in Markdown/notes and coarse facts in Claims. Lock stable keys before importing; never retire absent facts from partial inputs (missing is `unknown`).

## 2. Atomic write (`cx.tx`)

```python
from cruxible_client import Cruxible, Ref, cite
from schema import Decision, Mitigation  # .cruxible/schema.py

with Cruxible.connect() as cx:
    with cx.tx(because="Record mitigation and decision", accept="never") as tx:
        mit = tx.put(Mitigation(id="m1", owner="sec", active=True), cite=cite("docs/spec.md:10-18"))
        tx.put(
            Decision(id="d1", status="active", depends_on=[Ref("mitigation", "m1")]),
            cite=[cite("docs/adr.md#mfa"), cite("/abs/external/packet.md")],
            based_on=[(mit, "active")],
        )
        tx.update(Mitigation, "m2", active=False, keep_citations=True)  # keeps live non-self Captures
        tx.note("docs/notes.md", heading="Check", text="Verified.", about=["mitigation/m1"])
        tx.rebind("CLM-...", citation="a1b2c3d4e5f6", cite=cite("src/app.py:12-18"))
        tx.repin(all_stale=True)  # ok in same tx over pure citation-only tx.rebind
        tx.retire("CLM-...")  # or tx.retire(Decision, "old-d0", reason="superseded")
    receipt = tx.receipt  # hand proposal_id + candidate_digest to reviewer; do not dump full review
```

- `because=` must be 1 line `<= 280` chars. `role="observation"` requires unversioned `contracts=("domain.scan",)`. Set `Field(revision_evidence="accumulate")` on fields whose revisions should preserve prior primary Captures automatically (both manual and Line updates), or pass `keep_citations=True` on `tx.update(...)`. `cx.list(Model | "kind", limit=...)` auto-paginates up to `5000`. Submit colliding enum successions in their own proposal first. Use `dry_run=True` on foundational edits.

## 3. Provenance and governance

- **Primary sources:** cite primary authoritative sources (code lines, raw feeds/packets, complete scan Captures) on both `put` and `update`, never only self-authored summaries; if a verbal/meeting ruling is referenced by an incoming file, cite both. Cite complete scan Captures for negative Claims.
- **Paths:** workspace `cite("dir/f.py:10-20")` / `whole=True` stays live; external `cite("/abs/path")` snapshots into CAS. Never cite `.cruxible/`.
- **Guards and review:** reconcile stale-coordinate (`at=`) refusals against the new head. Never self-approve (even with auth off); commit `accept="never"` and wait once on an independent `reviewer`. Attestations never rebind or repin. Hand repeatable automation to `automate-state`.
