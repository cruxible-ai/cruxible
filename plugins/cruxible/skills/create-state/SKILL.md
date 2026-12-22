---
name: create-state
description: Define or extend Cruxible vocabulary and evidence-backed values for a user's domain, including preparing data that needs to become shared state.
---

# Create state

> Start with `cruxible orient`, `cruxible next`, and `.cruxible/floor/` (`current/` facts, `ontology/` schema/automation cards). Write via `cruxible python` typed by `.cruxible/schema.py` (`*Patch`/`*Row` in `.cruxible/schema_types.py`). Filter `SDK doc:` with `rg ... | head -40`; skip `advanced-sdk.md` and `cli-reference.md`.

## 1. Read state and prepare data

- Accepted state and `.cruxible/floor/` are durable memory; skip parallel session logs and never guess kinds, fields, or enums. CLI `--json` is compact single-line by default; heavy reads (`> 8 KiB` or `capture read`) auto-export to `.cruxible/inspect/` (`rg` the file or pass `--inline`).
- Point to source material unless drift detection, history, cross-source joins, or ephemeral sources require copying. Keep prose in Markdown/notes and raw feeds/reports/runs in Captures; model each durable entity as its own Subject with typed fields (never pack structured fields into a generic JSON-string field, and never mint disposable Subjects per run, commit, or waiver). Revise Claims in place so ledger history retains prior values. Use a link for a plain relationship; when a relationship has facts of its own, declare a Pair Subject keyed by its ends (`target: Ref[Target] = Field(key=True)`, `check: Ref[Check] = Field(key=True)`) and read or patch it by ID or `Ref`. Lock stable keys before importing; never retire absent facts from partial inputs (missing is `unknown`).

## 2. Atomic write (`cx.tx`)

```python
from cruxible_client import Cruxible, cite
from schema import Decision, Mitigation  # .cruxible/schema.py

with Cruxible.connect() as cx:
    with cx.tx(because="Record mitigation and decision", accept="never") as tx:
        mit = tx.put(Mitigation(id="m1", owner="sec", active=True), cite=cite("docs/spec.md:10-18"))
        tx.put(
            Decision(id="d1", status="active", depends_on=[mit]),
            cite=cite("docs/adr.md#mfa"),
            cite_by_field={"depends_on": cite("/abs/external/packet.md")},
            based_on=[(mit, "active")],
        )
        tx.update(Mitigation, "m2", active=False, keep_citations=True)  # keeps live non-self Captures
        tx.note("docs/notes.md", heading="Check", text="Verified.", about=[mit])  # mit is the Ref returned by put
        tx.rebind("CLM-...", citation="a1b2c3d4e5f6", cite=cite("src/app.py:12-18"))
        tx.repin(all_stale=True)  # ok in same tx over pure citation-only tx.rebind
        tx.retire("CLM-...")  # or tx.retire(Decision, "old-d0", reason="superseded")
    receipt = tx.receipt
    assert receipt is not None
    print(receipt.status, receipt.proposal_id)  # accepted writes also have receipt.accepted_coordinate
```

- Reuse the `Ref` from `tx.put` or construct `Ref(Mitigation, "m1")` for an existing Subject. Pin dependencies with `based_on=[(ref, "field")]` or `[(subject, "field")]` for a Subject read with `cx.get`. Use `cite_by_field` to override `cite` for individual Python field names.
- `because=` must be 1 line `<= 280` chars. Pin one live Claim per input with `based_on=[(ref, "field")]` (revisions or retirements prompt review in `next` while leaving the dependent live). Age evidence per ClaimType with `Field(policy=ClaimPolicy(evidence_stale_after="P7D"))`. `role="observation"` admits only its listed unversioned `contracts=("domain.scan",)` or an explicit `ClaimPolicy(evidence_admission_policy=...)`. Set `Field(revision_evidence="accumulate")` on fields whose revisions should preserve prior primary Captures automatically (both manual and Line updates), or pass `keep_citations=True` on `tx.update(...)`. `cx.list(Model | "kind", limit=...)` auto-paginates up to `5000`. On reads, `.key` preserves the authored key and `.id` is the canonical slug.

Preview enum succession separately, inspect `tx.receipt.affected_claims`, then submit with `accept="never"` in place of `dry_run=True` before using the new values.

```python
from cruxible_client import Cruxible
from schema import Decision

with Cruxible.connect() as cx:
    with cx.tx(because="Merge retired into closed", dry_run=True) as tx:
        tx.migrate_claim_type(
            Decision, "status", members=("active", "closed"),
            dispositions={"retired": "becomes:closed"},
        )
```

`Decision, "status"` selects the predicate. To infer the new type or enum members from a successor model, pass `from_model=NewDecision` in place of `members=`. After ClaimType succession is accepted, refresh the schema and restage affected pipelines and Lines with `tx.stage`. Review their Mandates before resuming settlement.

## 3. Provenance and governance

- **Primary sources:** cite primary authoritative sources (code lines, raw feeds/packets, complete scan Captures) on both `put` and `update`, never only self-authored summaries; if a verbal/meeting ruling is referenced by an incoming file, cite both. Cite complete scan Captures for negative Claims.
- **Paths:** workspace `cite("dir/f.py:10-20")` / `whole=True` stays live; external `cite("/abs/path")` snapshots into CAS. Snapshot line spans are capped at 200 lines. Use `whole=True` to cite a larger file in full. Never cite `.cruxible/`.
- **Guards and review:** reconcile stale-coordinate (`at=`) refusals against the new head. Never self-approve (even with auth off); commit `accept="never"` and wait once on an independent `reviewer`. Attestations never rebind or repin. Hand repeatable automation to `automate-state`.
