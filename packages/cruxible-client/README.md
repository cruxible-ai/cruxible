# Cruxible Python SDK

Typed, governed state for `cruxible python SCRIPT` (`cruxible python --check SCRIPT`). Generated `.cruxible/schema.py` holds `Subject` classes and re-exports `*Patch`/`*Row` `TypedDict`s from `.cruxible/schema_types.py` (refresh: `cruxible stub --out .cruxible/schema.py`). Filter bundled docs with `rg ... | head -40`; skip `advanced-sdk.md` / `cli-reference.md` unless needed.

## Signature quick-reference

| API | Signature | Notes |
|---|---|---|
| `cx.tx` | `cx.tx(*, because, dry_run=False, accept="if_allowed", at=...)` | Atomic write context (`because` 1 line `<= 280` chars); `tx.receipt` |
| `tx.schema` | `tx.schema(*models)` | Register/extend `Subject` kinds and `ClaimType` fields |
| `tx.put` | `tx.put(record, *, cite=None, based_on=None, role=None) -> Ref` | Create/replace a `Subject` and its field Claims |
| `tx.update` | `tx.update(Model, id, patch=None, /, *, cite=None, based_on=None, role=None, **fields)` | Partial field patch; scalar `None` on empty slot is no-op |
| `tx.rebind` | `tx.rebind(target=None, *, cite=None, file=None, section=None, snapshot=None, capture=None, citation=None)` | Rebind drifted citations (`citation=` accepts 12+ hex prefix) |
| `tx.repin` | `tx.repin(targets=None, *, all_stale=False, from_upstream=None, allow_value_changed=False)` | Refresh stale pins (same-tx ok over pure citation `tx.rebind`) |
| `tx.retire` | `tx.retire(Model, id, field=None, *, reason="was-rescinded", cite=None, with_claims=True)` | `reason`: `was-rescinded` \| `was-wrong` \| `superseded` |
| `tx.note` | `tx.note(file, *, text, about, heading=None, under=None)` | Append governed workspace note linked to Subjects |
| `tx.stage` | `tx.stage(pipe, *, provider=None, parameters=None, mandate=None, allow_create=None, expires=None, carry_lines=True, renew_mandate=False, line_name=None)` | Stage pipeline/Line/Mandate (`carry_lines` defaults Mandate to `propose`; `renew_mandate=True` is observation/non-widening only) |
| `tx.renew_mandate` | `tx.renew_mandate(mandate_name, *, line_name=None, preserve_scope=True, expires=None, expires_at=None, grants=None, scope=None, allow_create=None)` | Renew/restore settle Mandate in a separate reviewed tx |
| `cx.get` / `list` | `cx.get(Model \| ref, id=None, *, detail="summary", at=None)` / `cx.list(Model, *, limit=100, **filters)` | Typed reads (`obj.to_dict()`, `.proof(f)`, `.claims(f)`) |
| `cx.capture` | `cx.capture(capture_ref, *, max_bytes=4194304) -> CaptureView` | Fetch raw Capture bytes/JSON (`view.text()`, `view.json()`) |
| `cite` / `SnapshotEvidence` | `cite(target, *, lines=None, section=None, anchor=None, whole=False, snapshot=False, source_id=None, replace=False)` | Workspace paths stay live; external `/abs/path` snapshots into CAS (`SnapshotEvidence(snapshot=..., lines=..., whole=...)`) |
| `cx.pipeline` | `cx.pipeline(name, *, inputs, outputs=None, fn=None, refusals=(), description=None)` | Declare deterministic reducer pipeline |
| `cx.file_input` / `files_input` | `cx.file_input(name, *, capture_contract, logical_source, path_param="path", path=None, optional=False)` / `cx.files_input(name, *, glob, max_files=100)` | Single file or bounded path-sorted glob input (`CaptureView`) |
| `cx.state_input` | `cx.state_input(name, *, query=None, model=None, field=None, subject=None, subject_param=None)` | Claim record `{subject, value, ...}` (`field=` required) or named query |
| `pipe.publish_provider` / `test` | `pipe.publish_provider(file, *, wheelhouse=None, offline=False)` / `pipe.test(**inputs) -> (rows, GateOutcome)` | Build/publish reducer wheel (two-step if `Intent`) or test locally |

## Defining a vocabulary

```python
from __future__ import annotations
from datetime import date
from typing import Annotated, Literal
from cruxible_client import Cruxible, Field, Ref, Subject, cite

class Mitigation(Subject):
    owner: str
    active: bool

class Decision(Subject):
    kind = "sec.decision"
    status: Literal["active", "waived_temporary", "accepted_risk", "invalidated"]
    summary: Annotated[str, Field(max_len=400)]
    scan_ok: Annotated[bool | None, Field(role="observation", contracts=("sec.scan",))] = None
    depends_on: list[Ref[Mitigation]] = []
    review_by: date | None = None
```

- Types: `str`, `int`, `float`, `bool`, `date`, `datetime`, `Literal[...]`, `list[T]` (`cardinality="many"`), `T | None`, `Ref[K]` / `Ref[A | B]`. Strings have no 256-char default cap (64 KiB UTF-8 max).
- `Field(*, default=..., max_len=None, min_len=None, pattern=None, min=None, max=None, role=None, permitted_roles=None, key=False, description=None, predicate=None, evidence=None, contracts=None, ordered=False, max_items=None, list_value=False)`. `role="observation"` requires explicit unversioned `contracts=("sec.scan",)`. Submit colliding enum successions in their own proposal first.

## Atomic writes (`cx.tx`), reads, and `cite`

```python
with Cruxible.connect() as cx:
    with cx.tx(because="Seed decision", dry_run=False, accept="if_allowed") as tx:
        tx.schema(Mitigation, Decision)
        mit = tx.put(Mitigation(id="m1", owner="sec", active=True), cite=cite("docs/spec.md:10-18"))
        dec = tx.put(
            Decision(id="d1", status="active", summary="Require MFA", depends_on=[mit]),
            cite=[cite("docs/adr.md#mfa"), cite("feeds/tick_01.json", whole=True)],
            based_on=["mitigation/m1#active"],
        )
        tx.rebind("CLM-...", citation="a1b2c3d4e5f6", cite=cite("src/app.py:20-30"))
        tx.repin(all_stale=True)
    d = cx.get(Decision, "d1")                  # canonical lowercase ID; d.to_dict() for plain dict
    rows = cx.list(Decision, status="active")   # list[Decision]; d.proof("status"), d.conflicts()
```

- `tx.receipt` returns `TxReceipt`; refusals raise `TxRefusalError` (`.error_code`, `.candidates`, `.repair_line`). Use `dry_run=True` to preview and `accept="never"` to leave a proposal for an independent `reviewer`.
- `based_on`: accepts `"kind/id#field"`, `"CLM-<12+ hex>"`, or `(ref, "field")` (pin exact `"CLM-..."` on `cardinality="many"` fields with 2+ live Claims). Contended fields raise `ContendedClaimError` on attribute access.
- Always cite primary upstream sources (code lines, raw feeds/packets, complete scan Captures) on both `put` and `update`; never cite `.cruxible/`. Dynamic writes: `tx.put_raw(...)`, `tx.update_raw(...)`.

## Deterministic pipelines (`cx.pipeline`) and `tx.stage`

```python
from cruxible_provider_runtime import decline  # plain reducer; do NOT decorate with @derive

def check_mfa(scan):
    data = scan.json() if hasattr(scan, "json") else scan
    if data.get("ambiguous"):
        raise decline("ambiguous_scan", "Manual review required")
    return [{"id": data["id"], "scan_ok": True}]

pipe = cx.pipeline(
    "sec.check_mfa",
    inputs=cx.source_input("scan", capture_contract="sec.scan"),
    fn=check_mfa,
    outputs=Decision.emit(cx, fields=["scan_ok"]),
    refusals={"ambiguous_scan": "Manual review required"},
)
rows, verdict = pipe.test(scan={"id": "d1", "ambiguous": False})
with cx.tx(because="Register pipeline", accept="never") as tx:
    tx.stage(pipe)  # add provider="pkg/1.0.0", mandate="settle", expires="P30D" to bind Line+Mandate
```

- Return a `holds` list (up to 100 `{"target", "reason"}` items) alongside output lists to settle eligible rows under the Line's mandate and post held items to its inbox (`cx.inbox().list()`, `cx.inbox_ack(id)`, `cx.inbox_dismiss(id, reason=...)`). On succession, `tx.stage(pipe, provider=build, carry_lines=True)` carries Mandates as `propose`; restore normative/widened settle with `tx.renew_mandate(name, grants="settle", expires="P30D")` in a separate reviewed tx.

## CLI quick reference

```text
cruxible orient [--section lines|principals|sources]   # map workspace, floor paths, Docs: dir, head
cruxible next [--json] [--verbose]                     # compact JSON default (--pretty for indented)
cruxible get REF [--detail summary|evidence|why|history|incoming|proof|full] [--inline]
cruxible capture read DIGEST [--metadata-only|--inline] # exports decoded body to .cruxible/inspect/
cruxible query KIND [--limit N] [--all] [--json] [--inline]
cruxible source add|register|ingest|list | principal add NAME --key-dir DIR
cruxible proposal list [--status open|settled|all] | review ID [--json] [--include-changes]
cruxible proposal approve ID --signer-id reviewer --key PATH | withdraw ID --reason TEXT
cruxible line list | line run NAME [--json] [--full] [--inline] | procedure run NAME '{}' [--json]
cruxible repin ... | cruxible rebind ...               # heavy >8KiB reads auto-export to .cruxible/inspect/
```

## Exports

Primary (`cruxible_client`, 19 exports): `Cruxible`, `CruxibleClient`, `Subject`, `Ref`, `ref`, `Field`, `Tx`, `TxReceipt`, `TxRefusalError`, `TxStatus`, `cite`, `CitationSpec`, `SnapshotEvidence`, `GateOutcome`, `ContendedClaimError`, `SchemaDefinitionError`, `advanced`, `contracts`, `errors`. Low-level (`cruxible_client.advanced`, `docs/advanced-sdk.md`): includes `ChangeSetDraft` and `ProcedureSequence`.
