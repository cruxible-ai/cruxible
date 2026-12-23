# Cruxible Python SDK

Typed, governed state for `cruxible python SCRIPT` (`cruxible python --check SCRIPT`). Generated `.cruxible/schema.py` holds `Subject` classes and re-exports `*Patch`/`*Row` `TypedDict`s from `.cruxible/schema_types.py` (refresh: `cruxible stub --out .cruxible/schema.py`). Filter bundled docs with `rg ... | head -40`; skip `advanced-sdk.md` / `cli-reference.md` unless needed.

## Signature quick-reference

| API | Signature | Notes |
|---|---|---|
| `cx.tx` | `cx.tx(*, because, dry_run=False, accept="if_allowed", at=...)` | Atomic write context (`because` 1 line `<= 280` chars); `tx.receipt` |
| `tx.schema` | `tx.schema(*models)` | Register/extend `Subject` kinds and `ClaimType` fields |
| `tx.migrate_claim_type` | `tx.migrate_claim_type(Model, "field", members=..., dispositions=...)` | Preview with `dry_run=True` on `cx.tx`. Use `from_model=Successor` to infer the new type or members |
| `tx.put` | `tx.put(record, *, cite=None, cite_by_field=None, based_on=None, role=None) -> Ref` | Create/replace a `Subject`. `cite_by_field` overrides `cite` by Python field name |
| `tx.update` | `tx.update(Ref(Model, id) \| Model, ..., patch=None, *, cite=None, keep_citations=False, **fields)` | Partial patch; `tx.add_member` / `tx.remove_member` edit collection items |
| `tx.rebind` | `tx.rebind(target=None, *, cite=None, file=None, section=None, snapshot=None, capture=None, citation=None)` | Rebind drifted citations (`citation=` accepts 12+ hex prefix) |
| `tx.repin` | `tx.repin(targets=None, *, all_stale=False, from_upstream=None, allow_value_changed=False)` | Refresh stale pins (same-tx ok over pure citation `tx.rebind`) |
| `tx.retire` | `tx.retire(Model \| "CLM-...", id=None, field=None, *, reason="was-rescinded", cite=None)` | Single-arg `"CLM-..."` or Subject/field retire |
| `tx.note` | `tx.note(file, *, text, about, heading=None, under=None)` | Append governed workspace note (`about` takes `Ref` or `"kind/id"`) |
| `tx.stage` | `tx.stage(pipe, *, provider=None, mandate=None, replace_mandate=None, mandate_name=None, scope=None, expires=None, expires_at=None, enable=False, carry_lines=True)` | Stage/succeed pipeline+Line+Mandate (`replace_mandate` + `scope="from_pipeline"` for governed succession) |
| `tx.renew_mandate` | `tx.renew_mandate(mandate_name, *, line_name=None, preserve_scope=True, expires=None, expires_at=None, grants=None, scope=None, allow_create=None)` | Renew/restore settle Mandate (`expires_at` accepts ISO str or datetime) |
| `cx.get` / `list` | `cx.get(Model \| ref, id=None, *, detail="summary", at=None)` / `cx.list(Model \| "kind", *, limit=100, **filters)` | Typed/raw reads; `list` auto-paginates up to `5000` |
| `cx.next` | `cx.next(ref=None, *, expiring_within=None, since_result_digest=None, include_claimed=False, limit=None, cursor=None, on_unavailable_delta="full", skip_workspace_scan=False)` | Pass `ref` (Subject or live/retired Claim) to filter the grouped queue by subject/related identity membership (plus matching `subject_kind_undeclared` kind) and scan its cited files plus every file holding registered projection blocks; in 0.8.4 open proposals and unregistered blocks in unrelated files appear only in full `cx.next()`; inspect `.status.blocking` and `.status.held` separately |
| `cx.line` | `cx.line(name).run()` | Run one manual occurrence. Check `run.gate_outcome` for settlement, review or failure |
| `cx.capture` | `cx.capture(capture_ref, *, max_bytes=4194304) -> CaptureView` | Fetch raw Capture (`view.text`, `view.raw_bytes`, `view.json()`) |
| `cx.run_source_captures` | `cx.run_source_captures(run_id, *, include_derived=False) -> list[RunSourceCapture]` | Bounded primary consumed Captures for one `ProcedureRun` |
| `cite` / `SnapshotEvidence` | `cite(target, *, lines=None, match=None, section=None, anchor=None, whole=False, snapshot=False, source_id=None, media_type=None, replace=False, own_words=False)` | `match=` selects a unique exact line/block or JSON object by fields. Workspace paths stay live. External paths snapshot into CAS |
| `Pipeline` / `Emit` / `Derive` | `Pipeline(name, inputs=..., fn=...\|steps=..., output=Emit(...)\|outputs={...})` | Reusable declaration; `pipe.plan()`, `pipe.test()`, `pipe.write_types(cx)` |
| `cx.file_input` / `files_input` | `cx.file_input(name="source", *, capture_contract=None, logical_source=None, path_param="path", path=None, workspace=None, description=None, optional=False, model=None)` / `cx.files_input(name, *, glob, max_files=100)` | Single file or bounded path-sorted glob input (`CaptureView`) |
| `cx.state_input` | `cx.state_input(name, *, model=None, fields=None, field=None, query=None, subject=None)` | Model rows include canonical `subject_id`, authored key fields and present selected values. Emit the authored key |
| `pipe.test` / `cx.replay` | `pipe.test(cx_or_fn=None, /, *, inputs=None, isolated=False, from_run=None, evaluation_time=None, **input_overrides)` / `cx.replay(run_id)` | Simulated local/isolated/from-run test (`settled=False`) & daemon pinned replay |

## Defining a vocabulary

```python
from __future__ import annotations
from datetime import date
from typing import Annotated, Literal
from cruxible_client import Cruxible, Emit, Field, Ref, Subject, cite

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

- Types: `str`, `int`, `bool`, `date`, `datetime`, `Literal[...]`, `list[T]` (`cardinality="many"`), `T | None`, `Ref[K]` / `Ref[A | B]`. Use a scaled `int` (e.g. `confidence_pct: int`) for canonical numbers or a decimal `str` to preserve exact text. Strings have no 256-char default cap (64 KiB UTF-8 max).
- `Field(*, default=..., max_len=None, min_len=None, pattern=None, min=None, max=None, role=None, permitted_roles=None, key=False, description=None, predicate=None, evidence=None, revision_evidence="replace", contracts=None, ordered=False, max_items=None, list_value=False)`. `role="observation"` needs unversioned `contracts=("sec.scan",)`. Submit colliding enum successions in their own proposal first.

## Atomic writes (`cx.tx`), reads, and `cite`

```python
with Cruxible.connect() as cx:
    with cx.tx(because="Seed decision", dry_run=False, accept="if_allowed") as tx:
        tx.schema(Mitigation, Decision)
        mit = tx.put(Mitigation(id="m1", owner="sec", active=True), cite=cite("docs/spec.md:10-18"))
        dec = tx.put(
            Decision(id="d1", status="active", summary="Require MFA", depends_on=[mit]),
            cite=[cite("docs/adr.md#mfa"), cite("feeds/tick_01.json", whole=True)],
            based_on=[(mit, "active")],
        )
        tx.rebind("CLM-...", citation="a1b2c3d4e5f6", cite=cite("src/app.py:20-30"))
        tx.repin(all_stale=True)
    d = cx.get(Decision, "d1")                  # canonical lowercase ID; d.to_dict() for plain dict
    rows = cx.list(Decision, status="active")   # list[Decision]; d.proof("status"), d.conflicts()
```

- `tx.receipt` returns `TxReceipt`; refusals raise `TxRefusalError` (`.error_code`, `.candidates`, `.repair_line`). Use `dry_run=True` to preview and `accept="never"` to leave a proposal for an independent `reviewer`.
- `based_on` accepts `(ref, "field")`, `(subject, "field")` from `cx.get`, `"kind/id#field"` or `"CLM-<12+ hex>"`. Pin an exact Claim for `cardinality="many"` fields with 2+ live Claims. Contended fields raise `ContendedClaimError` on attribute access.
- Always cite primary upstream sources (code lines, raw feeds/packets, complete scan Captures) on both `put` and `update`; never cite `.cruxible/`. Dynamic writes: `tx.put_raw(...)`, `tx.update_raw(...)`.

## Deterministic pipelines (`cx.pipeline`) and `tx.stage`

```python
from cruxible_provider_runtime import decline  # plain reducer; do NOT decorate with @derive

def check_mfa(scan):
    data = scan.json()
    if data.get("ambiguous"):
        raise decline("ambiguous_scan", "Manual review required")
    return [{"id": data["id"], "scan_ok": True}]

with Cruxible.connect() as cx:
    pipe = cx.pipeline(
        "sec.check_mfa",
        inputs=cx.source_input("scan", capture_contract="sec.scan"),
        fn=check_mfa,
        output=Emit(Decision, fields=("scan_ok",)),
        refusals={"ambiguous_scan": "Manual review required"},
    )
    trial = pipe.test(scan={"id": "d1", "ambiguous": False})  # PipelineTestResult (.status, .writes, .refusal)
    with cx.tx(because="Register pipeline", accept="never") as tx:
        tx.stage(pipe)  # add provider="pkg/1.0.0", mandate="settle", expires="P30D" to bind Line+Mandate
```

- Return a `holds` list (up to 100 `{"target", "reason"}` items) alongside output lists to settle eligible rows under the Line's mandate and post held items to its inbox (`cx.inbox().list()`, `cx.inbox_ack(id)`, `cx.inbox_dismiss(id, reason=...)`). On succession, `tx.stage(pipe, provider=build, carry_lines=True)` carries Mandates as `propose`; restore normative/widened settle with `tx.renew_mandate(name, grants="settle", expires="P30D")` in a separate reviewed tx.

## CLI quick reference

```text
cruxible orient [--section lines|principals|sources]   # map workspace, floor paths, Docs: dir, head
cruxible next [REF] [--json] [--verbose]               # optional Subject/Claim ref; compact JSON default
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

Primary (`cruxible_client`): `Cruxible`, `CruxibleClient`, `Subject`, `Ref`, `ref`, `Field`, `ClaimPolicy`, `CLEAR`, `Tx`, `TxReceipt`, `TxRefusalError`, `TxStatus`, `cite`, `CitationSpec`, `SnapshotEvidence`, `CaptureView`, `GateOutcome`, `RunSourceCapture`, `ClaimAttestationSigner`, `LocalEd25519ClaimAttestationSigner`, `LocalClaimAttestationKeyUnavailable`, `ContendedClaimError`, `SchemaDefinitionError`, `Resolved*`, `PolicyAuthorityDelta`, `advanced`, `contracts`, `errors`. Escape hatch (`cruxible_client.advanced`, 15 exports, `docs/advanced-sdk.md`): approval/signing, `Pipeline` errors, `FileEvidence`, `SlotRef`, `Duration`, `AccessProfile`, `WholeValueUnavailable`, `observe_next_workspace`. Wire contracts live under `cruxible_client.contracts`.
