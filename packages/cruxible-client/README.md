# Cruxible Python SDK

Typed, governed state for `cruxible python SCRIPT` (type-check with `cruxible python --check SCRIPT`).
Advanced/low-level APIs live in `cruxible_client.advanced` and `docs/advanced-sdk.md`.

Generated `.cruxible/schema.py` holds plain `Subject` classes and `Patch` `TypedDict`s (~2-3 KB for 10 kinds; refresh via `cruxible stub --out .cruxible/schema.py` or `cx.stub()`).

### Defining a vocabulary

Declare `Subject` subclasses inline or import them from `schema`. `tx.schema(...)` registers or evolves `SubjectKind` + `ClaimType` definitions in the **same atomic proposal** as value writes:

```python
from datetime import date
from typing import Annotated, Literal
from cruxible_client import Cruxible, Field, NeedsReview, Ref, Subject, cite

class Mitigation(Subject):
    owner: str
    active: bool

class Decision(Subject):
    kind = "sec.decision"
    status: Literal["active", "waived_temporary", "accepted_risk", "invalidated"]
    summary: Annotated[str, Field(max_len=400)]
    depends_on: list[Ref[Mitigation]] = []
    review_by: date | None = None
```

Supports `str`, `int`, `float`, `bool`, `date`, `datetime`, `Literal[...]`, `list[T]`, `T | None`, `Ref[K]` (or `Ref[A | B]`), and `Field(key=True, max_len=..., role=..., description=...)`. Strings have no 256-char default cap (physical bound: 64 KiB UTF-8).

## Atomic writes (`cx.tx`) and evidence (`cite`)

```python
with Cruxible.connect() as cx:
    with cx.tx(because="Seed decision", dry_run=False, accept="if_allowed") as tx:
        tx.schema(Mitigation, Decision)
        mit = tx.put(Mitigation(id="m1", owner="sec", active=True), cite=cite("docs/spec.md:10-18"))
        dec = tx.put(
            Decision(id="d1", status="active", summary="Require MFA", depends_on=[mit]),
            cite=[cite("docs/adr.md#mfa"), cite("evidence/audit.json", whole=True)],
        )
        tx.update(Mitigation, mit, active=False)
        tx.note("docs/notes.md", heading="Check", under="Notes", text="Verified.", about=[dec])
        tx.retire(Decision, "old-d0", reason="superseded")
```

- `tx.receipt` returns compact `TxReceipt`; refusals raise `TxRefusalError` (`.error_code`, `.candidates`, `.repair_line`).
- Dynamic escape hatches: `tx.put_raw(kind, id, fields=None, cite=..., **kw)` and `tx.update_raw(...)`.
- `cite(target, *, lines=None, section=None, anchor=None, whole=False, replace=False)` handles `path:a-b`, `path#anchor`, heading `section=(...)`, external CAS snapshots, and `CAP-...` digests. `cx.section(...)` also works in `cite=`.
- Retained-citation warnings cap at 5 lines (`.retained_citations_omitted` counts the rest). Use `dry_run=True` to preview, `accept="never"` to leave a proposal for an independent `reviewer`.

## Plain-value reads

```python
d = cx.get(Decision, "d1")                  # plain values, list[T], bare canonical Ref[K]
rows = cx.list(Decision, status="active")   # list[Decision]
d.proof("status")                           # winning ClaimView provenance
d.claims("status")                          # all live ClaimViews (or d.conflicts())
cx.get("sec.decision/d1").claims("status")  # generic KnowledgeCard read
```

Fields with 2+ live contending Claims raise `ContendedClaimError` on attribute access.

## Deterministic gates (`@cx.gate`)

```python
@cx.gate(name="sec.check_mfa", inputs={"scan": cx.source_input("scan", capture_contract="sec.raw_scan")})
def check_mfa(scan: dict) -> Decision:
    if scan.get("ambiguous"):
        raise NeedsReview("Manual review required", code="ambiguous_scan")
    return Decision(id=scan["id"], status="active")

with cx.tx(because="Register or succeed gate", accept="never") as tx:
    tx.gate(check_mfa, mandate="settle", expires="P30D", renew_mandate=True)
```

`renew_mandate=True` renews a `settle` Mandate in the same reviewed proposal. Use `cx.target(Model, fields=...)` or `Model.emit(cx, fields=...)` with `cx.pipeline(...)`.

## Bounded read-only SQL (`cx.sql`)

```python
res = cx.sql(
    "SELECT subject_id, predicate, value FROM v_sec_decision WHERE value = ?",
    ("active",),
    limit=100,
)
```

Single `SELECT`/`WITH` only (`READ_ONLY`, strict authorizer, timeout, row limit, 2 MiB cap, optional `at=...`). Logical views: `claims`, `subjects`, `claim_types`, `subject_kinds`, `citations` (C14 + derived-capture fail-closed redaction), and lazy `v_<kind>`.

## Exports

Primary (`cruxible_client`): `Cruxible`, `CruxibleClient`, `Subject`, `Ref`, `ref`, `Field`, `Tx`, `TxReceipt`, `TxRefusalError`, `TxStatus`, `cite`, `CitationSpec`, `gate`, `GateFunction`, `GateSpec`, `GateOutcome`, `NeedsReview`, `ContendedClaimError`, `SchemaDefinitionError`, `SqlReadResponse`, `advanced`, `contracts`, `errors`. Everything else: `cruxible_client.advanced` (`docs/advanced-sdk.md`).
