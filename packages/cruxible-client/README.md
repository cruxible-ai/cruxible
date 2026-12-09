# Cruxible Python SDK

Typed, governed state for `cruxible python SCRIPT` (static type-check: `cruxible python --check SCRIPT`).
When searching bundled docs with `rg`, pipe to `| head -40` and skip `advanced-sdk.md` / `cli-reference.md` (780+ KB) unless you need low-level detail. Generated `.cruxible/schema.py` holds `Subject` classes, `*Patch` `TypedDict`s, and `*Row` `TypedDict`s for pipeline reducers (refresh file via `cruxible stub --out .cruxible/schema.py`; `cx.stub()` returns the source text).

## Defining a vocabulary

Declare `Subject` subclasses inline or import from `schema`. Non-key scalar fields in generated stubs default to `T | None = None`; subclassing a concrete `Subject` inherits its parent `kind` unless overridden.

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

- Types: `str`, `int`, `float`, `bool`, `date`, `datetime`, `Literal[...]`, `list[T]` (maps to `cardinality="many"`), `T | None`, `Ref[K]` / `Ref[A | B]` (construct via `Ref(kind, id)` or `Ref("kind/id")`; `.id`, `.kind`, `.canonical`). `Subject.to_dict()` returns a plain dict. Strings have no 256-char default cap (64 KiB UTF-8 max).
- `Field(*, default=..., max_len=None, min_len=None, pattern=None, min=None, max=None, role=None, permitted_roles=None, key=False, description=None, predicate=None, evidence=None, contracts=None, ordered=False, max_items=None, list_value=False)`.
- `role="observation"` requires explicit unversioned `contracts=("sec.scan",)` (no `@version` suffix; or `evidence="self"` / `evidence="none"`).
- `tx.schema(...)` creates/extends kinds and fields atomically with value writes. For **enum succession** colliding with a `tx.update` on the same Claim, submit the schema change in its own proposal first.

## Atomic writes (`cx.tx`), `based_on`, and evidence (`cite`)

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
        tx.note("docs/notes.md", heading="Check", under="Notes", text="Verified.", about=[dec])
        tx.rebind("CLM-...", citation="a1b2c3d4e5f6", cite=cite("src/app.py:20-30"))  # batch rebinds
        tx.repin(all_stale=True)  # allowed over pure citation-only tx.rebind in the same tx
        tx.retire(Decision, "old-d0", reason="superseded")  # was-rescinded | was-wrong | superseded
    with cx.tx(because="Disable m1 after packet review") as tx2:  # separate tx avoids slot_set_twice
        tx2.update(Mitigation, mit, active=False, cite=cite("/abs/external/packet.md"))
```

- `tx.put(record, *, cite=None, based_on=None, role=None) -> Ref[S]`; `tx.update(Model, subject_id, patch=None, /, *, cite=None, based_on=None, role=None, **fields) -> Ref[S]` (partial patch; scalar `None` on an empty slot is a no-op); `tx.rebind(target, *, cite=None, file=None, section=None, snapshot=None, capture=None, citation=None) -> Tx` (`citation=` takes a citation digest or 12+ hex prefix); `tx.repin(targets=None, *, all_stale=False, from_upstream=None, allow_value_changed=False) -> Tx` (same-tx ok over pure citation-only `tx.rebind`; value changes still refuse); `tx.retire(..., reason='was-rescinded' | 'was-wrong' | 'superseded')`; `tx.stage(pipe, ...) -> Tx`; dynamic: `tx.put_raw(...)`, `tx.update_raw(...)`.
- `because=` on `cx.tx(...)` must be a single line `<= 280` chars for Claim writes (checked client-side before sending). `tx.receipt` returns `TxReceipt`; refusals raise `TxRefusalError` (`.error_code`, `.candidates`, `.repair_line`). Use `dry_run=True` to preview and `accept="never"` to leave a proposal for an independent `reviewer`.
- `based_on`: accepts `"kind/id#field"`, `"CLM-<12+ hex>"`, or `(ref, "field")`. On a `cardinality="many"` field with 2+ live Claims, pin exact `"CLM-..."` IDs to avoid `based_on_ambiguous`.
- `cite(target, *, lines=None, section=None, anchor=None, whole=False, snapshot=False, source_id=None, media_type=None, replace=False, own_words=False)`:
  - **Workspace paths** (`"dir/f.py:10-20"`, `"dir/f.md#anchor"`, `section=("H1", "H2")`, bare `"dir/f.json"`, or `whole=True`) stay live `WorkspaceSourceSpec` citations preserving portable repo-relative paths and drift checks.
  - **External paths** (`"/abs/path/packet.md"`) snapshot directly into CAS with zero copying or renaming into the workspace. Pass `snapshot=True` (or `source_id=` / `replace=` / `media_type=`) to force a detached CAS snapshot of a workspace file.
  - Existing Captures accept `CaptureRef` or `"CAP-..."`. Never place cited files under protected `.cruxible/`.
  - **Always cite primary upstream sources** (code lines, raw feeds/packets, complete scan Captures) on both initial `put` and `update` status revisions, never only self-authored audit summaries. When a verbal or meeting ruling is also referenced by an incoming file or packet, cite both the referencing primary source and the recorded note.

## Plain-value reads, `repin`, and `rebind`

```python
d = cx.get(Decision, "d1")                  # canonical lowercase ID; d.to_dict() for plain dict
rows = cx.list(Decision, status="active")   # list[Decision]
d.proof("status")                           # winning ClaimView provenance
d.claims("status")                          # all live ClaimViews (also d.conflicts())
cx.get("sec.decision/d1").claims("status")  # generic KnowledgeCard read
cx.repin(all_stale=True, because="Checked upstream change", dry_run=True)
cx.rebind("CLM-...", file="src/app.py:20-30", because="Line shifted after refactor")
```

Fields with 2+ contending live Claims raise `ContendedClaimError` on attribute access. `cx.rebind(...)` accepts `file=`, `section=`, `snapshot=`, `snapshot_id=`, `snapshot_section=`, `snapshot_replace=`, `capture=`, `from_capture=`, `citation=`, `because=`, `dry_run=`, `accept=`, `at=`. Inside `cx.tx(...)`, `tx.repin(...)` is allowed over pure citation-only `tx.rebind(...)` on upstream Claims; value-changing upstream modifications still require a separate transaction.

## Deterministic pipelines (`cx.pipeline`) and `tx.stage`

```python
from schema import Decision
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
rows, verdict = pipe.test(scan={"id": "d1", "ambiguous": False})  # checks row contract -> GateOutcome
with cx.tx(because="Register pipeline", accept="never") as tx:
    tx.stage(pipe)  # add provider="pkg/1.0.0", mandate="settle", expires="P30D" to bind Line+Mandate
```

- Multi-input / multi-target: pass `inputs={"feed": cx.file_input("feed", capture_contract="...", logical_source="...", path_param="archive"), "policy": cx.state_input("policy", model=Policy, field="active", subject="default")}` (single `{subject, value}` Claim view; use `query=` for row lists) and `outputs=[Model.emit(cx, fields=...), ...]` (or `outputs={...}` or `fn=`). Reducers emit plain dicts (`list[T]` for `cardinality="many"`, including `[]`). `state_input(..., model=M, field="...")` always requires `field=`.
- `cx.files_input("feeds", glob="feeds/**/*.json", max_files=100)` passes a path-sorted list of CaptureViews. Read each path with `view.coordinate["relative_path"]` and its content with `view.json()`, `view.text`, or `view.raw_bytes`. Zero matches yields an empty list. For one optional file, use `cx.file_input(..., path="config.json", optional=True)`; the reducer receives one view or `None`. In `pipe.test(...)`, supply a list of samples for a glob and a single sample or `None` for the optional file.
- Return a `holds` list of up to 100 items alongside the named output lists to send individual items for review. For example, `{"advisory": good_rows, "holds": [{"target": "ADV-2", "reason": "Missing version"}]}` settles eligible rows under the Line’s mandate and posts the held item to its inbox by default. A mixed run returns `review_required` with the accepted coordinate. Use `cx.inbox().list()`, `cx.inbox_ack(item_id)`, and `cx.inbox_dismiss(item_id, reason=...)` to review and dispose of the items.
- Publish standalone reducers with `cruxible provider publish FILE --pipeline NAME --yes --json [--offline ...]` (no `@derive`; `CaptureView` has `.json()`, `.text`, `.raw_bytes`). On succession, `tx.stage(pipe, line_name=..., mandate="settle"|"propose"|"none", renew_mandate=True)` carries Lines; `pipe.bind_line(name, max_authority="settle", parameters={...}, mandate="settle", expires="P30D")` returns a `ChangeSetDraft` (call `.submit()` or combine via `ChangeSetDraft.merge(d1, d2, ...)`; `cx.line(name).renew_mandate(...).preview()` renews).

## CLI quick reference

```text
cruxible orient [--section lines|principals|sources]   # map workspace, Docs: dir, and head
cruxible next [--json] [--verbose]                     # compact JSON (alternatives w/ --verbose)
cruxible get REF [--detail summary|evidence|why|history|incoming|proof|full]
cruxible query KIND [--limit N] [--all] [--json]       # default 50, max 5000 (or --all)
cruxible source add|register|ingest|list               # manage workspace & snapshot sources
cruxible principal add NAME --key-dir DIR | list       # create / list signing principals
cruxible proposal list [--all|--status open|settled|all]  # defaults to open only
cruxible proposal review ID [--json] [--include-changes]  # --changes-from N --changes-limit 50..200
cruxible proposal approve ID --signer-id reviewer --key PATH  # independent reviewer signature
cruxible proposal withdraw ID --reason TEXT            # close an unneeded proposal
cruxible line list [--json]                            # list bound Lines
cruxible line run NAME [--json]                        # execute a bound Line
cruxible procedure run NAME '{}' [--json]              # accepts file path, '-', or inline JSON
cruxible repin ... | cruxible rebind ...               # refresh stale pins / drifted cites
```

## Exports

Primary (`cruxible_client`, 18 exports): `Cruxible`, `CruxibleClient`, `Subject`, `Ref`, `ref`, `Field`, `Tx`, `TxReceipt`, `TxRefusalError`, `TxStatus`, `cite`, `CitationSpec`, `GateOutcome`, `ContendedClaimError`, `SchemaDefinitionError`, `advanced`, `contracts`, `errors`. Low-level (`cruxible_client.advanced`, `docs/advanced-sdk.md`): includes `ChangeSetDraft` and `ProcedureSequence`.
