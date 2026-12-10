---
name: create-state
description: Define or extend Cruxible vocabulary and evidence-backed values for a user's domain, including preparing data that needs to become shared state.
---

# Create state

> Start with `cruxible orient`, `cruxible next`, and `.cruxible/floor/`. Write through `cruxible python` typed by `.cruxible/schema.py`. Open the `SDK doc:` path printed by orient only when you hit an unfamiliar parameter (filter with `rg ... | head -40`; skip `advanced-sdk.md` and `cli-reference.md` unless needed).

## 1. Read live state and keep sessions lean

- Accepted state and `.cruxible/floor/` are the durable memory; do not maintain parallel session-note logs or re-read old one-off write scripts.
- Run `cruxible orient` and `cruxible next`, and read `.cruxible/schema.py` before writing. Filter JSON inline (for example `cruxible next --json | jq ...`) instead of writing temp files and parsing in a second turn.
- Never guess kinds, fields, or enum values from memory. Reuse accepted Claims instead of re-deriving settled facts.

## 2. Point vs. copy and data readiness

- Point to source material (governed files, remote sources, or snapshots) unless a judgment must notice changes, a consumer needs prior values, a cross-source join needs the value, or the source forgets.
- Keep prose in workspace Markdown or linked notes; hold only coarse durable facts in typed Claims.
- Before importing data, lock down row grain and stable keys (avoid mutable labels or row numbers), normalize identifiers, nulls, and duplicates, and never retire absent facts from a partial input. Missing is `unknown` unless the source is a complete enumeration.

## 3. Canonical atomic write (`cx.tx`)

```python
from __future__ import annotations

from cruxible_client import Cruxible, Ref, cite
from schema import Decision, Mitigation  # generated in .cruxible/schema.py

with Cruxible.connect() as cx:
    with cx.tx(because="Record mitigation and decision", accept="never") as tx:
        mit = tx.put(Mitigation(id="m1", owner="sec", active=True), cite=cite("docs/spec.md:10-18"))
        tx.put(
            Decision(id="d1", status="active", depends_on=[Ref("mitigation", "m1")]),
            cite=[cite("docs/adr.md#mfa"), cite("/abs/external/packet.md")],
            based_on=[(mit, "active")],
        )
        tx.update(Mitigation, "m2", active=False, cite=cite("docs/spec.md:20-25"))
        tx.rebind("CLM-...", citation="a1b2c3d4e5f6", cite=cite("src/app.py:12-18"))
        tx.repin(all_stale=True)  # allowed in the same tx over pure citation-only tx.rebind
        tx.retire(Decision, "old-d0", reason="superseded")  # was-rescinded | was-wrong | superseded
    receipt = tx.receipt  # trust tx.receipt; do not dump full proposal review before handing off
    snap = cx.get(Decision, "d1").to_dict()  # plain dict snapshot of accepted reads
```

- Keep `because=` single-line and `<= 280` chars. For `tx.schema(...)`, `role="observation"` needs explicit unversioned `contracts=("domain.scan",)` (`CaptureShape="foreign_span"` is the default for file spans). Submit colliding enum successions in their own proposal first.
- Dry-run (`dry_run=True`) when changing foundational Claims, inspect verdicts and blast radius, then commit and hand `tx.receipt.proposal_id` and `candidate_digest` to an independent reviewer. After committing a proposal, wait once on the reviewer instead of polling `cruxible proposal list`.

## 4. Provenance, guards, and governance

- **Primary sources, not summaries:** on both initial `tx.put` and `tx.update`, cite primary authoritative sources (code lines, raw feeds/packets, complete scan Captures), never only self-authored summaries. When a verbal or meeting ruling is also referenced by an incoming file or packet, cite both the referencing primary source and the recorded note.
- **External vs. workspace `cite()`:** external paths (`cite("/abs/path")`) snapshot into CAS without copying into the workspace. Workspace paths (`"dir/f.py:10-20"`, bare `"dir/f.json"`, `whole=True`) stay live citations preserving repo-relative paths. Never place cited files under `.cruxible/`.
- **Positive vs. negative Claims:** cite exact passages for positive facts; for negative Claims ("no matches in `src/`"), cite a complete scan Capture (an unrun or incomplete scan is `unknown`).
- **Compare-and-set and stale coordinates:** pass the observed coordinate/expectation guard (`at=`). On a stale-coordinate refusal, re-read and reconcile instead of dropping guards or retrying blindly. Pair Subject ends are immutable.
- **Governance ceremony:** cold changes (trust boundaries, provider publishes, vocabulary, settle grants beyond observations) always need review; warm changes (bounded observation settle grants, enabling runs) take one grant; hot writes follow ordinary `cx.tx` policy. Never self-approve, even with auth off; a proposal is not accepted state until an acceptance receipt coordinate lands. Attestations never rebind drifted citations or refresh stale pins. Hand repeatable automation to `automate-state`.
