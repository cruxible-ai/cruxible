# Cruxible Python SDK

Typed, governed state for `cruxible python SCRIPT` (static type-check: `cruxible python --check SCRIPT`).
When searching bundled docs with `rg`, pipe to `| head -40` and skip `advanced-sdk.md` / `cli-reference.md` (780+ KB) unless you need low-level detail. Generated `.cruxible/schema.py` holds `Subject` classes and `Patch` `TypedDict`s (refresh via `cruxible stub --out .cruxible/schema.py` or `cx.stub()`).

## Defining a vocabulary

Declare `Subject` subclasses inline or import from `schema`. Non-key scalar fields in generated stubs default to `T | None = None`; subclassing a concrete `Subject` inherits its parent `kind` unless overridden.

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
    scan_ok: Annotated[bool | None, Field(role="observation", contracts=("sec.scan@1",))] = None
    depends_on: list[Ref[Mitigation]] = []
    review_by: date | None = None
```

- Types: `str`, `int`, `float`, `bool`, `date`, `datetime`, `Literal[...]`, `list[T]` (maps to `cardinality="many"`), `T | None`, `Ref[K]` / `Ref[A | B]`. Strings have no 256-char default cap (64 KiB UTF-8 max).
- `Field(*, default=..., max_len=None, min_len=None, pattern=None, min=None, max=None, role=None, permitted_roles=None, key=False, description=None, predicate=None, evidence=None, contracts=None, ordered=False, max_items=None, list_value=False)`.
- `role="observation"` requires explicit `contracts=("contract@1",)` (or `evidence="self"` / `evidence="none"`).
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
        tx.update(Mitigation, mit, active=False, cite=cite("/abs/external/packet.md"))
        tx.note("docs/notes.md", heading="Check", under="Notes", text="Verified.", about=[dec])
        tx.rebind("CLM-...", cite=cite("src/app.py:20-30"))  # batch multiple rebinds in one tx
        tx.retire(Decision, "old-d0", reason="superseded")
```

- `tx.put(record, *, cite=None, based_on=None, role=None) -> Ref[S]`; `tx.update(Model, subject_id, patch=None, /, *, cite=None, based_on=None, role=None, **fields) -> Ref[S]`; `tx.rebind(target, *, cite=None, file=None, section=None, snapshot=None, capture=None, citation=None) -> Tx`; dynamic: `tx.put_raw(...)`, `tx.update_raw(...)`.
- `tx.receipt` returns `TxReceipt`; refusals raise `TxRefusalError` (`.error_code`, `.candidates`, `.repair_line`). Use `dry_run=True` to preview and `accept="never"` to leave a proposal for an independent `reviewer`.
- `based_on`: accepts `"kind/id#field"`, `"CLM-<12+ hex>"`, or `(ref, "field")`. On a `cardinality="many"` field with 2+ live Claims, pin exact `"CLM-..."` IDs to avoid `based_on_ambiguous`.
- `cite(target, *, lines=None, section=None, anchor=None, whole=False, snapshot=False, source_id=None, media_type=None, replace=False, own_words=False)`:
  - **Workspace paths** (`"dir/f.py:10-20"`, `"dir/f.md#anchor"`, `section=("H1", "H2")`, bare `"dir/f.json"`, or `whole=True`) stay live `WorkspaceSourceSpec` citations preserving portable repo-relative paths and drift checks.
  - **External paths** (`"/abs/path/packet.md"`) snapshot directly into CAS with zero copying or renaming into the workspace. Pass `snapshot=True` (or `source_id=` / `replace=` / `media_type=`) to force a detached CAS snapshot of a workspace file.
  - Existing Captures accept `CaptureRef` or `"CAP-..."`. Never place cited files under protected `.cruxible/`.
  - **Always cite primary upstream sources** (code lines, raw feeds/packets, complete scan Captures) on both initial `put` and `update` status revisions, never only self-authored audit summaries.

## Plain-value reads, `repin`, and `rebind`

```python
d = cx.get(Decision, "d1")                  # canonical lowercase ID; plain values + bare Ref[K]
rows = cx.list(Decision, status="active")   # list[Decision]
d.proof("status")                           # winning ClaimView provenance
d.claims("status")                          # all live ClaimViews (also d.conflicts())
cx.get("sec.decision/d1").claims("status")  # generic KnowledgeCard read
cx.repin(all_stale=True, because="Checked upstream change", dry_run=True)
cx.rebind("CLM-...", file="src/app.py:20-30", because="Line shifted after refactor")
```

Fields with 2+ contending live Claims raise `ContendedClaimError` on attribute access. `cx.rebind(...)` accepts `file=`, `section=`, `snapshot=`, `snapshot_id=`, `snapshot_section=`, `snapshot_replace=`, `capture=`, `from_capture=`, `citation=`, `because=`, `dry_run=`, `accept=`, `at=`; batch multiple rebinds in one proposal with `tx.rebind(...)` inside `with cx.tx(...):`.

## Deterministic gates (`@cx.gate`) and pipelines (`cx.pipeline`)

```python
@cx.gate(name="sec.check_mfa", inputs={"scan": cx.source_input("scan", capture_contract="sec.raw_scan")})
def check_mfa(scan: dict) -> Decision:
    if scan.get("ambiguous"):
        raise NeedsReview("Manual review required", code="ambiguous_scan")
    return Decision(id=scan["id"], status="active", summary="MFA verified")

with cx.tx(because="Register or succeed gate", accept="never") as tx:
    tx.gate(check_mfa, mandate="settle", expires="P30D", renew_mandate=True)
```

- Multi-input / multi-target automation: `pipe = cx.pipeline(name, inputs={"feed": cx.file_input(path_param="archive"), "state": cx.state_input(Model)}, outputs=[Model.emit(cx, fields=...)], refusals=[...])`. Reducer outputs may emit `list[T]` directly for `cardinality="many"` fields (including `[]`).
- Bind lines with `pipe.bind_line(name, parameters={"archive": "feeds/tick_01.json"}, mandate="settle", expires="P30D")`. Combine multiple line drafts into one proposal with `ChangeSetDraft.merge(d1, d2, ...)` (never mutate `._members`). Renew mandates with `cx.line(name).renew_mandate(...).preview()`.
- Provider package helpers live in **`cruxible_provider_runtime`** (`from cruxible_provider_runtime import decline, derive`; `CaptureView.raw_bytes()` / `.text()`), published via `cruxible provider publish FILE --pipeline NAME --yes --json [--offline ...]`.

## CLI quick reference

```text
cruxible orient [--section lines|principals|sources]   # map workspace, Docs: dir, and head
cruxible next [--json]                                 # review queue (drifted, stale, open)
cruxible get REF [--detail summary|evidence|why|history|incoming|proof|full]
cruxible query KIND [--limit N] [--json]               # list Subjects of a kind
cruxible source add|register|ingest|list               # manage workspace & snapshot sources
cruxible principal add NAME --key-dir DIR | list       # create / list signing principals
cruxible proposal list [--all|--status open|settled|all]  # defaults to open only
cruxible proposal review ID [--json]                   # inspect changes before approving
cruxible proposal approve ID --signer-id reviewer --key PATH  # independent reviewer signature
cruxible proposal withdraw ID --reason TEXT            # close an unneeded proposal
cruxible line run NAME [--json]                        # execute a bound Line
cruxible procedure run NAME '{}' [--json]              # accepts file path, '-', or inline JSON
cruxible repin ... | cruxible rebind ...               # refresh stale pins / drifted cites
```

## Exports

Primary (`cruxible_client`): `Cruxible`, `CruxibleClient`, `Subject`, `Ref`, `ref`, `Field`, `Tx`, `TxReceipt`, `TxRefusalError`, `TxStatus`, `cite`, `CitationSpec`, `gate`, `GateFunction`, `GateSpec`, `GateOutcome`, `NeedsReview`, `ContendedClaimError`, `SchemaDefinitionError`, `advanced`, `contracts`, `errors`. Low-level (`cruxible_client.advanced`, `docs/advanced-sdk.md`): includes `ChangeSetDraft` and `ProcedureSequence`.
