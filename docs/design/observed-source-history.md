# Observed Source History Design

**Status:** Design specification (0.8.0 — design only; implementation scheduled for 0.9.0)
**Scope:** Automatic, derived observed source revision history built over Cruxible's existing operational exhaust and native `SourceRegistration` bindings.

---

## 1. Purpose, Scope, and Non-Goals

### 1.1 Problem statement

External evidence sources (workspace files, wildcard file sets, remote feeds, and detached snapshots) change independently of Cruxible's governed ledger. Operators, reviewers, and audit tools need to answer:

- What distinct byte contents has Cruxible observed for a source over time, and in what order?
- When was a particular revision first observed and most recently confirmed?
- Was a gap between two observations of identical bytes continuous, broken by a confirmed absence, or broken by an unreadable interval?
- Which observations arrived even when downstream automation was held, refused, or produced no accepted Claim changes?

### 1.2 Governing boundaries

1. **0.8.0 vs. 0.9.0 release split:** This document defines the complete 0.9.0 architecture alongside 0.8.0's native `SourceRegistration` binding (`ReadNode(source_id=...)`). No new operational journal event kinds, SQLite index tables, compiler revisions, or served read endpoints are added in 0.8.0.
2. **Automatic and derived, never governed bookkeeping:** Observed source history is maintained automatically from Cruxible's durable operational acquisition and observation records. It introduces:
   - **0** extra governed revision artifacts,
   - **0** extra proposals or approval workflows,
   - **0** extra accepted ledger generations,
   - **0** extra CAS body copies (content-addressed bodies are stored once per distinct digest), and
   - **0** agent-side bookkeeping or manual revision numbering.
3. **Strict separation from business acceptance:** Observed source revisions track what external source state Cruxible observed. Governed business revisions track what the instance accepted into `ledger.git` (Claims, Subjects, or explicit `SourceRegistration` updates). A held or refused Line run writes zero accepted business state yet still advances observed source history; conversely, accepting or retiring Claims writes no observed source revision unless an external source is actually observed.
4. **Strict separation from Trigger landing semantics:** Capture-landing Triggers fire on newly committed `produced_capture` landings. Re-observing unchanged bytes continues to reuse the existing Capture envelope and skip `produced_capture` so Triggers do not re-fire on unchanged content, while observed source history still records the observation and extends the active revision's confirmed span.

---

## 2. Inventory of Existing Acquisition and Observation Records

Cruxible already records almost every fact needed for observed source history across four existing durable surfaces:

| Layer | Location in codebase | What it records today |
|---|---|---|
| **Governed source authority** | `packages/cruxible-client/src/cruxible_client/contracts/sources.py`, `ReadNode(source_id=...)` in `contracts/procedures/nodes.py` | Portable, path-free `SourceRegistration` (`workspace`, `remote`, `snapshot`) and native Procedure source reads (`ReadNode.reads_source`), without fake `workspace.file@1` sentinel paths. |
| **Procedure exhaust journal (`procedure-exhaust-v1`)** | `src/cruxible_core/exhaust/records.py`, `src/cruxible_core/procedures/execution.py`, `src/cruxible_core/service/procedures/source_inputs.py` | Hash-chained, fenced operational events: `source_request_derived`, `source_read`, `source_acquisition`, `produced_capture`. |
| **Daemon file-read receipts & manifests** | `packages/cruxible-client/src/cruxible_client/contracts/workspace_file.py` | `SourceReadReceipt` (`playbill-source-read-receipt-v1`) for single files and `SourceReadManifest` (`playbill-source-read-manifest-v1`) citing a canonical sorted `SourceReadManifestEntries` CAS body (`SourceReadManifestEntry` per matched file) for batched globs. |
| **Content observation store** | `capture_observations` protocol in `src/cruxible_core/procedures/execution.py` | Records `(capture_contract_digest, content_digest, capture_digest)` observation spans (`earliest`, `latest`, `run_id`, `node_id`, `actor_id`, run-free Procedure lineage) for every fetched Capture, whether newly created or reused. |
| **Disposable journal index** | `src/cruxible_core/exhaust/journal_index.py` (schema v16) | Rebuildable SQLite projections: `capture_selectors`, `capture_source_tallies`, `source_capture_landings` (O(1) partition `source:<source_id>` lookup), and `proof_locators` (`receipt:`, `capture:`, `occurrence:`, `source_read:`). |
| **Capture erasure journal (`capture-erasure-v1`)** | `packages/cruxible-client/src/cruxible_client/contracts/capture_erasure.py` | Durable `capture_erasure` records (`CaptureErasureRecord`) recording authorized destruction of CAS body bytes while retaining the Capture envelope, its digest, and its `commitment.digest`. |

### 2.1 Existing per-class observation paths

- **Workspace single file via `workspace.file@1` acquiring provider calls:**
  - Daemon `WorkspaceFileReader.read(...)` produces a `SourceReadReceipt` (`bytes_digest`, `byte_length`, kernel-confirmed `relative_path`, `workspace_binding_digest`, `logical_source`, `read_at`) and journals `source_read`.
  - Acquiring calls journal `source_acquisition` citing a chunked, run-free `ACQUIRED_MEMBERS_BODY_V1` CAS body (`src/cruxible_core/procedures/execution.py:6344`). By design, the members body omits run IDs and per-member timestamps so unchanged calls reproduce the same content-addressed body; the enclosing `source_acquisition` record stores only the call-level observation span (`earliest_observed_at` / `latest_observed_at`). If bytes are new, `produced_capture` is journaled; if bytes match an earlier reusable Capture, `produced_capture` is skipped while `source_read`, `source_acquisition`, and `capture_observations.observe(...)` are still recorded.
- **Native workspace `ReadNode(source_id=...)` binding (`src/cruxible_core/service/procedures/source_inputs.py`):**
  - `bind_governed_source_inputs` calls `WorkspaceFileReader.read(...)` to obtain a verified `SourceReadReceipt`, stores the raw bytes and constructed Capture envelope in CAS, and binds the `LandedCaptureRunInputV1` material into the run admission record.
  - Unlike `workspace.file@1` provider calls, native `ReadNode(source_id=...)` workspace binding currently stores the CAS body and Capture envelope **without** journaling `source_read` or `produced_capture` (cataloged as Gap 5 below).
- **Direct admissions via `service_admit_source_capture`:**
  - Store the Capture envelope and journal `produced_capture` under partition `source:<source_id>`.
- **Workspace wildcard glob (`workspace.files@1`):**
  - `WorkspaceFileReader` produces a `SourceReadManifest` referencing `entries_digest` (the CAS digest of sorted `SourceReadManifestEntries`, with `entry_count == 0` for an empty match) and journals `source_read`.
  - Acquiring calls journal `source_acquisition` (carrying `empty_glob` metadata when zero files matched) and track `empty_glob_receipts` / `dropped_members` in run state.
- **Remote sources (`RemoteSourceSpec` or acquiring provider calls):**
  - Direct admissions (`service_admit_source_capture`) verify origin containment, freshness, budgets, and CAS integrity, then append `produced_capture` under partition `source:<source_id>` with `source_id`, `source_class`, `source_digest`, `logical_source`, `capture_digest`, and `capture_contract_digest`.
  - Provider fetch calls journal `source_request_derived`, `provider_invocation_completed`, `source_acquisition`, and (when not reused) `produced_capture`.
- **Snapshot sources (`SnapshotSourceSpec`):**
  - Bytes are content-addressed in universal CAS (`spec.body_digest`, `spec.byte_length`).
  - Observation time is the immutable acceptance timestamp of the exact `Source:<source_id>` generation (`_snapshot_observed_at` in `source_inputs.py`), never wall-clock `evaluation_time`. A snapshot drifts only when a governed successor `SourceRegistration` replaces `body_digest`.

---

## 3. Minimum Missing Facts

Inspecting the inventory above reveals **six narrow gaps** that prevent faithful revision folding today—specifically around **confirmed absence vs. unknown intervals**, **reused observations**, **native `ReadNode(source_id=...)` workspace journaling**, and **per-member acquisition timestamps**:

### Gap 1: Unsuccessful reads before acquisition journaling

When `WorkspaceFileReader.read(...)` fails (`WorkspaceFileReadRefused` with `path_class` in `missing`, `unreadable`, `permission_denied`, `symlink`, `non_regular`, `outside_root`, `protected`, `size_budget`, `binding`), or when a remote fetch or source admission fails before `source_acquisition` is written, the run terminates with a refusal in `attempt_finalized` but does not emit a structured observation-outcome record keyed to the target source identity.

- **Why it matters:** Without recording failed reads against the source identity, `A` followed by `permission_denied` followed by `A` looks identical to `A` followed by `A` and would falsely claim uninterrupted continuity.
- **Minimum missing fact:** Emit one compact operational journal record (e.g., `source_observation_outcome` in `procedure-exhaust-v1`, or an explicit outcome payload on refused `source_read`/`source_acquisition`) containing only:
  - canonical `source_key` (Section 4.1),
  - `outcome_kind`: `"observed_bytes"` | `"confirmed_absent"` | `"read_failed"`,
  - `failure_class`: closed enum when `outcome_kind == "read_failed"` (`"permission_denied"`, `"unreadable"`, `"symlink"`, `"non_regular"`, `"outside_root"`, `"protected"`, `"size_budget"`, `"binding"`, `"transport_error"`, `"timeout"`, `"provider_refused"`, `"materialization_unavailable"`),
  - `observed_at`: UTC microsecond instant of the attempt,
  - `scope_kind`: `"exact_target"` | `"wildcard_selection"`,
  - `receipt_digest`: optional digest of an associated `SourceReadReceipt` or `SourceReadManifest`.
  - **Prohibited fields:** no raw bytes, no host filesystem paths, no credentials or query tokens.

### Gap 2: Confirmed absence vs. empty wildcard selections

`SourceReadManifest` supports `entry_count == 0`, and `source_acquisition` records `empty_glob` metadata, but existing records do not distinguish:

1. **Confirmed absence of an exact target:**
   - A clean, authorized `workspace.file` check on exact relative path `P` whose parent directories are traversed without error and whose kernel lookup returns `ENOENT` (`path_class == "missing"`).
   - An authoritative remote response explicitly attesting non-existence (e.g., an operation returning a typed `confirmed_absent` observation under its contract, distinct from transport failure or `403`/`5xx`).
   - Result: records `outcome_kind = "confirmed_absent"` for exact target `P`.
2. **Empty wildcard selection (`entry_count == 0`) or missing wildcard member:**
   - **Rule:** A wildcard manifest that omits member `M` (including an empty glob with `entry_count == 0`) **never by itself proves `confirmed_absent` for `M`**.
   - Reasons: the glob pattern may have changed, `max_files` truncation may have stopped enumeration (`may_truncate`), a symlink/non-regular/oversized/unreadable entry may have been skipped, or a subdirectory may have been unreadable.
   - Result: an empty glob records an observation for the *selection* (`scope_kind = "wildcard_selection"`), never synthesizing `confirmed_absent` records for previously seen individual members. Confirmed absence for a specific member `M` requires either an exact-target check on `M` returning clean `ENOENT` or an untruncated, zero-refusal scan that explicitly attests complete directory enumeration for the exact matching selector.

### Gap 3: Unreadable or dropped wildcard members

Today, `SourceReadManifestEntries` records only the files that were opened and hashed successfully. If a batched glob encounters a member `M` that fails (`permission_denied`, `unreadable`, `symlink`, `size_budget`), `M` is dropped from the manifest (and recorded only as a run-level `dropped_members` flag on the node).

- **Why it matters:** Without per-member failure attribution, an unreadable member is indistinguishable from a deleted file or a pattern mismatch.
- **Minimum missing fact:** Alongside the frozen `SourceReadManifest` v1 (which stays byte-immutable for provenance), emit a compact operational `refused_members` list in the accompanying `source_observation_outcome` (one `(member_selector, failure_class)` pair per refused candidate, bounded by the read's candidate cap). Each refused candidate maps to `outcome_kind = "read_failed"` for `(source_key, member_selector)`, creating an explicit unknown interval rather than silent omission or false absence.

### Gap 4: Consuming reuse-inclusive observation events instead of landings alone

Because Capture reuse intentionally skips `produced_capture` when bytes are unchanged, the existing `capture_selectors` / `source_capture_landings` tables only see *newly committed* Capture envelopes, not reused re-observations.

- **Minimum design change:** The 0.9.0 derived history projector consumes `source_read`, `source_acquisition`, direct `source:*` `produced_capture` events, and `source_observation_outcome`, ordering each observation by its **fetch/read instant** (recovered per Gap 5 and Gap 6 below) rather than the reused Capture envelope's original creation `observed_at`.

### Gap 5: Native `ReadNode(source_id=...)` workspace binding journals no `source_read` event

In 0.8.0, `bind_governed_source_inputs` (`src/cruxible_core/service/procedures/source_inputs.py`) invokes `WorkspaceFileReader.read(...)` and stores the resulting bytes and Capture envelope in CAS, but does **not** append a `source_read` (or `produced_capture`) record to `procedure-exhaust-v1`. Successful native admissions record their `LandedCaptureRunInputV1` bindings inside the run's `admission_bound` journal event (`src/cruxible_core/procedures/execution.py:3424`), while failed native workspace reads return a typed admission refusal before execution starts (`src/cruxible_core/service/procedures/procedure_runs.py:3842`) and write no journal record at all.

- **Why it matters:** Without a journaled observation record on native workspace binding, a rebuild of `journal_index.sqlite` from `procedure-exhaust-v1` cannot observe native `ReadNode(source_id=...)` workspace reads uniformly alongside `workspace.file@1` reads, cannot distinguish repeated identical reads from a single read, and has zero historical record of pre-execution admission refusals.
- **0.9.0 recording and recovery rule:**
  - **New 0.9.0 runs:** `bind_governed_source_inputs` appends a durable `source_read` (citing `SourceReadReceipt`, `source_key = ("source", source_id, "")`, `bytes_digest`, `byte_length`, `capture_digest`, and `read_at`) on every successful native workspace read (whether new or reused), and emits `source_observation_outcome` (`confirmed_absent` or `read_failed`) when `WorkspaceFileReader.read(...)` refuses at admission.
  - **Historical pre-0.9.0 runs:** The 0.9.0 cold projector recovers pre-0.9.0 native workspace observations only where a durable `admission_bound` record's `LandedCaptureRunInputV1` (`landing_cursor = "source-workspace:<source_id>:..."`) cites a retained CAS Capture envelope (using that envelope's `observed_at` and the `admission_bound` `record_digest`), explicitly acknowledges that pre-0.9.0 native admission refusals are unjournaled, and never synthesizes missing pre-0.9.0 intermediate observations or failed-read records.

### Gap 6: `source_acquisition` retains only a nullable call-level span, no receipt join key, and glob manifests record max member time

In `src/cruxible_core/procedures/execution.py:6386`, `_journal_acquisition` deliberately keeps `ACQUIRED_MEMBERS_BODY_V1` run-free and time-free so unchanged calls content-address to the exact same CAS body. The enclosing `source_acquisition` journal record writes nullable `observed.earliest` and `observed.latest` timestamps across all acquired members without carrying a `receipt_digest` to join against `source_read`. Separately, for batched glob reads (`src/cruxible_core/procedures/execution.py:4881`), `SourceReadManifest.read_at` records the **maximum** member read timestamp across the manifest rather than each individual member's exact read instant.

- **Why it matters:** When a single acquiring call fetches multiple distinct members (or multiple Capture outputs) at different instants, `source_acquisition` alone cannot assign distinct `observed_at` timestamps to individual members, cannot be joined directly to `source_read` by `receipt_digest`, and historical glob `SourceReadManifest.read_at` values only upper-bound earlier members in the same batch.
- **0.9.0 recording and recovery rule (preserving run-free `ACQUIRED_MEMBERS_BODY_V1`):**
  - **Single-file workspace reads (`workspace.file@1` and 0.9.0 native `ReadNode`):** Recover the exact read instant from `SourceReadReceipt.read_at` on the `source_read` record (correlated to `source_acquisition` by `(run_id, occurrence_path, capture_digest)` in pre-0.9.0 journals, and by an explicit `receipt_digest` / `source_observation_outcome` link in 0.9.0).
  - **Batched glob workspace reads (`workspace.files@1`):** In 0.9.0, record per-member `(member_selector, read_at)` instants in the run-scoped `source_observation_outcome` (keeping `SourceReadManifest` v1 frozen). For **historical pre-0.9.0 glob manifests**, fall back to `SourceReadManifest.read_at` (the batch maximum) and classify those recovered member timestamps as **approximate** (`timestamp_precision = "approximate_manifest_max"`), never presenting them as exact per-member instants.
  - **Single-member acquiring calls:** When `observed.earliest` and `observed.latest` are non-null and equal, recover the exact fetch instant directly from `source_acquisition` (zero additional journal bytes).
  - **Multi-member acquiring calls (`observed.earliest != observed.latest` or distinct per-member fetch times):** Keep `ACQUIRED_MEMBERS_BODY_V1` completely unchanged (still run-free and time-free for CAS deduplication) and record per-member `(member_selector, observed_at)` in the run-scoped `source_observation_outcome` emitted alongside `source_acquisition`.
  - **Historical pre-0.9.0 multi-member `source_acquisition` records:** When no exact per-member timestamp exists and `observed.latest` is non-null (or when both span fields are null, falling back to the Capture envelope's `observed_at`), deterministically order by that fallback instant with `timestamp_precision = "approximate_span"` (breaking ties with `record_digest` and `member_selector` in `order_key`).

---

## 4. Derived Observed Source Revision View

### 4.1 Canonical source identity (`source_key`)

Observed revisions are partitioned by a canonical, portable, host-path-free `source_key = (scope, target_id, member_selector)`:

| Source origin | `scope` | `target_id` | `member_selector` |
|---|---|---|---|
| Governed single-target `SourceRegistration` (`workspace`, `remote`, `snapshot`) | `"source"` | `source_id` | `""` |
| Governed multi-member / glob source | `"source"` | `source_id` | Normalized portable `relative_path` (from `SourceReadManifestEntry.relative_path`) or logical member key |
| Unregistered single-target workspace or provider fetch | `"logical"` | `logical_source` | `""` |
| Unregistered batched wildcard glob (`workspace.files@1`) | `"logical"` | `logical_source` | Normalized portable `relative_path` (or `""` for the glob selection itself) |

- Every `member_selector` uses kernel-confirmed real component names (`SourceReadManifestEntry.relative_path`), matching Cruxible's real-name law so case-variant aliases do not split one file into two histories.
- Raw host paths and embedded URI credentials never enter `source_key`.

### 4.2 Deterministic observation addressing (`observation_id`)

Every observation in the derived view has a content-derived identity independent of SQLite rowids, insertion order, or process memory:

```text
observation_id = typed_digest(
    Sha256Value,
    "cruxible-source-observation-v1",
    {
        "source_key": [scope, target_id, member_selector],
        "record_digest": <enclosing journal record_digest>,
        "receipt_digest": <SourceReadReceipt/SourceReadManifest digest or "">,
        "member_selector": <member_selector>,
        "outcome_kind": <"observed_bytes" | "confirmed_absent" | "read_failed">,
    },
)
```

- **Batched wildcard manifests:** One `SourceReadManifest` produces one observation per `SourceReadManifestEntry` (addressed by `receipt_digest = source_read_manifest_digest(manifest)` + `member_selector = entry.relative_path`) plus one `read_failed` observation per entry in `refused_members`.
- **Single-target reads and reused captures:** Addressed by the run's `source_acquisition` / `source_read` `record_digest` (and `receipt_digest` when present), so two separate fetches that reuse the same `capture_digest` produce two distinct `observation_id`s with their respective `observed_at` timestamps.
- **Direct source admissions (`source:<source_id>`):** Addressed by the `produced_capture` `record_digest` with `receipt_digest = envelope.run_receipt_digest`.
- **Deduplication within one acquisition step:** Because historical `source_acquisition` records do not carry `receipt_digest`, when a single acquiring call journals both `source_read` and `source_acquisition` within the same `(run_id, occurrence_path)`, the projector correlates them deterministically by `(run_id, occurrence_path, capture_digest, member_selector)` (and by explicit `receipt_digest` on 0.9.0 `source_observation_outcome` records) and emits exactly one observation per read event (never double-counting the same read).

### 4.3 Deterministic total order across reuse, overlapping reads, manifests, and rebuilds

Observations for a given `source_key` are ordered strictly by the tuple:

```text
order_key = (
    observed_at_utc_us,   # int: UTC microseconds when the read/observation occurred
    record_digest,        # str: sha256 of the durable journal record
    receipt_digest,       # str: sha256 of SourceReadReceipt/Manifest, or ""
    member_selector,      # str: UTF-8 canonical member selector
)
```

Properties guaranteed by `order_key`:

1. **Rebuild invariance:** Rebuilding the SQLite index from raw journal partitions in any partition scan order yields the exact same `order_key` sequence and the exact same revision numbers.
2. **Reuse fidelity:** A reused Capture's observation uses the current fetch's `observed_at_utc_us` (from `source_read.receipt.read_at` / `SourceReadManifest.read_at`, the single-member `source_acquisition` span, or the 0.9.0 per-member timestamp record from Gap 6—falling back to `source_acquisition.latest_observed_at` only for historical pre-0.9.0 multi-member records), never the older reused envelope creation time.
3. **Concurrent / overlapping reads:** If Run 1 reads `source_key` at `t1` and journals slowly while Run 2 reads at `t2 > t1` and journals first, `order_key` places `t1` before `t2`. On live incremental catch-up, an out-of-order insertion at `t1` triggers a local suffix refold for **only that single `source_key`** starting from `t1`—O(suffix of one source), never touching other sources.
4. **Snapshot immutability:** A `SnapshotSourceSpec` uses its immutable acceptance timestamp (`_snapshot_observed_at`), so repeated runs against an unchanged snapshot never manufacture fake later timestamps or spurious revisions.

### 4.4 Revision folding law (continuity and read-gap semantics)

Given the ordered observations $o_1, o_2, \dots, o_n$ for one `source_key`, fold state `(rev_no, last_state, last_body_digest)` starts at `(0, "none", None)` and transitions on each observation $o_i$ as follows:

| Observation $o_i$ | Condition | Assigned `rev_no` | New fold state | Meaning |
|---|---|---|---|---|
| `observed_bytes(body=X)` | `last_state == "observed_bytes"` AND `last_body_digest == X` | `rev_no` (unchanged) | `(rev_no, "observed_bytes", X)` | **Continuity holds:** extends current revision's `last_observed_at` and increments `observation_count`. |
| `observed_bytes(body=X)` | `rev_no == 0` OR `last_state != "observed_bytes"` OR `last_body_digest != X` | `rev_no + 1` | `(rev_no + 1, "observed_bytes", X)` | **New observed revision:** initial observation, byte change, return after confirmed absence, or return after unknown read gap. Records `preceded_by = last_state`. |
| `confirmed_absent` | Always | `None` (no revision) | `(rev_no, "confirmed_absent", None)` | **Confirmed absence:** recorded in timeline; breaks continuity so a future `observed_bytes(X)` opens `rev_no + 1`. |
| `read_failed(failure_class)` | Always | `None` (no revision) | `(rev_no, "unknown_gap", None)` | **Unknown interval:** recorded in timeline with `failure_class`; breaks continuity without claiming absence, so a future `observed_bytes(X)` opens `rev_no + 1`. |

Key invariants enforced by this fold:

- **No silent bridging across gaps:** `A` -> `read_failed` -> `A` always produces revisions `[1, None, 2]` (never `[1, None, 1]`), because Cruxible cannot prove the external source stayed equal to `A` while unreadable.
- **Confirmed absence is never conflated with unknown gap:** Every non-bytes timeline entry explicitly distinguishes `confirmed_absent` from `unknown_gap` (with its typed `failure_class`), and every opened revision records `preceded_by` (`"initial"` | `"bytes_changed"` | `"confirmed_absent"` | `"unknown_gap"`).
- **Content-change reappearance creates a new historical revision without duplicating bytes:** `A` -> `B` -> `A` assigns revision 3 to the returning `A` while pointing at the exact same CAS `body_digest = sha256(A)`.

---

## 5. Worked Traces

### 5.1 Primary agreed trace: `A, A, B (held), B, A`

Assume a live governed source (`source_id = "vendor-feed"`, single target) observed five times in order:

1. **$t_1$ (`A`):** First read observes body `A` (`sha256(A)`). Stored in CAS; new Capture `cap_A` committed; downstream Line settles Claims.
2. **$t_2$ (`A`):** Second read observes identical bytes `A`. Capture `cap_A` is **reused** (`produced_capture` skipped so Triggers do not re-fire; `source_acquisition` recorded at $t_2$); no-op business run.
3. **$t_3$ (`B`, held):** Third read observes changed body `B` (`sha256(B)`). Stored in CAS; new Capture `cap_B` committed; downstream Line **holds** the run (e.g., pending human review or hold item) — **0 accepted business writes, 0 ledger generations**.
4. **$t_4$ (`B`):** Fourth read observes identical bytes `B`. Capture `cap_B` is reused (`source_acquisition` recorded at $t_4$).
5. **$t_5$ (`A`):** Fifth read observes body `A` again (upstream reverted to `A`). `sha256(A)` already exists in CAS — **0 new body copies stored**; `source_acquisition` recorded at $t_5$.

| Obs # | Time | Event source | `outcome_kind` | `body_digest` | Business write | Assigned `rev_no` | `preceded_by` |
|---:|---|---|---|---|---|---:|---|
| 1 | $t_1$ | `source_read` + `source_acquisition` + `produced_capture` | `observed_bytes` | `sha256(A)` | Settled | **1** | `initial` |
| 2 | $t_2$ | `source_read` + `source_acquisition` (reused `cap_A`, no `produced_capture`) | `observed_bytes` | `sha256(A)` | No-op | **1** | *(extends rev 1)* |
| 3 | $t_3$ | `source_read` + `source_acquisition` + `produced_capture` | `observed_bytes` | `sha256(B)` | **Held (0 accepted writes)** | **2** | `bytes_changed` |
| 4 | $t_4$ | `source_read` + `source_acquisition` (reused `cap_B`, no `produced_capture`) | `observed_bytes` | `sha256(B)` | None | **2** | *(extends rev 2)* |
| 5 | $t_5$ | `source_read` + `source_acquisition` (CAS body `sha256(A)` already present) | `observed_bytes` | `sha256(A)` | Any | **3** | `bytes_changed` |

**Derived revision summary for `("source", "vendor-feed", "")`:**

| `rev_no` | `body_digest` | `first_observed_at` | `last_observed_at` | `observation_count` | `preceded_by` |
|---:|---|---|---|---:|---|
| 1 | `sha256(A)` | $t_1$ | $t_2$ | 2 | `initial` |
| 2 | `sha256(B)` | $t_3$ | $t_4$ | 2 | `bytes_changed` |
| 3 | `sha256(A)` | $t_5$ | $t_5$ | 1 | `bytes_changed` |

**Accounting invariants checked:**
- Observations recorded: **5**
- Per-observation revision assignment: **`[1, 1, 2, 2, 3]`** (**3** observed revisions)
- Distinct CAS bodies stored: **2** (`sha256(A)`, `sha256(B)`)
- Added governed revision artifacts / proposals / reference writes / accepted generations: **0**

### 5.2 Continuity and read-gap traces

#### Trace B: Unknown gap between identical bytes (`A, permission_denied, A`)

| Obs # | `outcome_kind` | Detail | Assigned `rev_no` | Continuity state |
|---:|---|---|---:|---|
| 1 | `observed_bytes` | `sha256(A)` | **1** | `observed_bytes(A)` |
| 2 | `read_failed` | `failure_class = "permission_denied"` | `None` | `unknown_gap` (NOT `confirmed_absent`) |
| 3 | `observed_bytes` | `sha256(A)` | **2** | `observed_bytes(A)` (`preceded_by = "unknown_gap"`) |

Outcome: **3 observations, 2 revisions (`[1, None, 2]`), 1 distinct CAS body.** Continuity is not falsely asserted across the unreadable interval.

#### Trace C: Confirmed absence vs. unknown gap (`A, confirmed_absent, A, permission_denied, B`)

| Obs # | `outcome_kind` | Detail | Assigned `rev_no` | Continuity state |
|---:|---|---|---:|---|
| 1 | `observed_bytes` | `sha256(A)` | **1** | `observed_bytes(A)` |
| 2 | `confirmed_absent` | Exact-target clean `ENOENT` | `None` | `confirmed_absent` |
| 3 | `observed_bytes` | `sha256(A)` | **2** | `observed_bytes(A)` (`preceded_by = "confirmed_absent"`) |
| 4 | `read_failed` | `failure_class = "permission_denied"` | `None` | `unknown_gap` |
| 5 | `observed_bytes` | `sha256(B)` | **3** | `observed_bytes(B)` (`preceded_by = "unknown_gap"`) |

Outcome: **5 observations, 3 revisions (`[1, None, 2, None, 3]`), 2 distinct CAS bodies.**

#### Trace D: Wildcard glob omission vs. unreadable member

Suppose `glob = "feeds/*.json"` under `logical_source = "vendor.feeds"`:

1. **Manifest 1 ($t_1$):** `entries = [a.json (A), b.json (B)]`, `refused_members = []`.
   - `a.json`: Rev 1 (`A`). `b.json`: Rev 1 (`B`).
2. **Manifest 2 ($t_2$):** `entries = [a.json (A)]`, `refused_members = []` (`b.json` absent from manifest; no exact-target absence check).
   - `a.json`: extends Rev 1 (`A`).
   - `b.json`: **no observation emitted** — missing from a wildcard manifest alone does **not** prove `confirmed_absent`.
3. **Manifest 3 ($t_3$):** `entries = [a.json (A)]`, `refused_members = [(b.json, "unreadable")]`.
   - `a.json`: extends Rev 1 (`A`).
   - `b.json`: `read_failed(unreadable)` -> records `unknown_gap` for `b.json`, breaking `b.json`'s continuity if `b.json` is later read again.

---

## 6. Incremental Maintenance, Cost Model, and Rebuildability

The derived view lives in disposable SQLite tables inside `exhaust/journal_index.sqlite` (schema bump in 0.9.0), alongside `capture_selectors` and `source_capture_landings`:

```sql
CREATE TABLE IF NOT EXISTS source_observations (
    obs_digest        TEXT PRIMARY KEY,
    stream_id         INTEGER NOT NULL,
    source_scope      TEXT NOT NULL,     -- 'source' | 'logical'
    source_target     TEXT NOT NULL,     -- source_id or logical_source
    member_selector   TEXT NOT NULL,     -- '' or normalized relative_path
    observed_at_us    INTEGER NOT NULL,  -- UTC microseconds
    record_digest     TEXT NOT NULL,
    receipt_digest    TEXT NOT NULL,     -- '' when none
    outcome_kind      TEXT NOT NULL,     -- 'observed_bytes' | 'confirmed_absent' | 'read_failed'
    body_digest       TEXT,              -- sha256:... when observed_bytes
    byte_length       INTEGER,
    capture_digest    TEXT,              -- sha256:... when Capture committed/reused
    contract_digest   TEXT,              -- CaptureContract digest when known
    failure_class     TEXT,              -- non-null when read_failed
    rev_no            INTEGER,           -- NULL for confirmed_absent / read_failed
    preceded_by       TEXT               -- 'initial' | 'bytes_changed' | 'confirmed_absent' | 'unknown_gap'
);

CREATE INDEX IF NOT EXISTS source_obs_order
    ON source_observations(stream_id, source_scope, source_target, member_selector,
                           observed_at_us, record_digest, receipt_digest, member_selector);

CREATE TABLE IF NOT EXISTS source_revisions (
    stream_id         INTEGER NOT NULL,
    source_scope      TEXT NOT NULL,
    source_target     TEXT NOT NULL,
    member_selector   TEXT NOT NULL,
    rev_no            INTEGER NOT NULL,
    body_digest       TEXT NOT NULL,
    byte_length       INTEGER,
    first_obs_digest  TEXT NOT NULL,
    last_obs_digest   TEXT NOT NULL,
    first_observed_at INTEGER NOT NULL,
    last_observed_at  INTEGER NOT NULL,
    observation_count INTEGER NOT NULL CHECK(observation_count >= 1),
    preceded_by       TEXT NOT NULL,
    contract_digest   TEXT,
    PRIMARY KEY(stream_id, source_scope, source_target, member_selector, rev_no)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS source_history_progress (
    stream_id         INTEGER PRIMARY KEY,
    last_record_id    INTEGER NOT NULL
);
```

### 6.1 Cost model guarantees

- **Incremental catch-up (common monotonic path):** Advances `source_history_progress` from `last_record_id` only over newly appended journal records. For each new observation whose `order_key` is strictly after the tail of its `(stream_id, source_scope, source_target, member_selector)`, folding inspects **1** tail row (`ORDER BY ... DESC LIMIT 1`) and performs **O(1)** writes.
- **Out-of-order concurrent arrival:** When a new observation arrives with `order_key` earlier than the tail of its own `source_key`, only the suffix of that single `source_key` at and after the insertion point is refolded—O(suffix of one source), independent of total instance size or total number of sources.
- **Reads:** Listing revisions or observations for a `source_key` is a single bounded index range scan on `source_revisions` / `source_observations` with keyset pagination—O(page size), never scanning the journal or decoding bodies.
- **Cold rebuild:** Deleting `journal_index.sqlite` (or upgrading its schema) replays retained exhaust records in a single sequential pass and reconstructs identical `source_observations` and `source_revisions` without invoking any Provider, reading any workspace file, or writing to `ledger.git`.

---

## 7. Access Control, Retention, and Erasure Rules

### 7.1 Access control (disclosure parity)

- **Restricted CaptureContracts:** Each observation records its `contract_digest`. On read, the daemon checks `capture_body_access(contract)` (`open` vs. `restricted`) against the caller's `BodyAccessContext.can_read_restricted` (C14 parity):
  - Authorized callers (`can_read_restricted=True`) receive the full revision/observation metadata and may fetch retained CAS bytes via existing Capture read endpoints.
  - Unauthorized callers (`can_read_restricted=False`) never receive restricted body bytes or restricted payload details. For observations under a restricted CaptureContract, metadata views redact sensitive fields (replacing restricted body/locator detail with the standard `BodyRestricted` marker, matching `withhold_run_values` in `src/cruxible_core/service/discovery/runs.py`) and direct body reads refuse.
- **No host-path or secret leakage:** Because `source_key` and `source_observation_outcome` store only portable `source_id`, `logical_source`, normalized repo-relative `member_selector`, and closed `failure_class` tokens, neither the index nor read surfaces can leak host filesystem roots or URL credentials.

### 7.2 Retention

- **Operational exhaust lifecycle:** Observations live in `procedure-exhaust-v1` (and the disposable SQLite index), governed by the instance's operational exhaust retention rather than permanent accepted-ledger storage.
- **`never_materialize` contracts:** When a CaptureContract sets `body_retention = "never_materialize"`, CAS holds no body bytes, but the observation still carries the verified `body_digest` (`commitment.digest`) and `byte_length`. Revisions still advance deterministically with `body_status = "not_materialized"` and zero body storage.
- **Unretained / pruned bodies:** If an optional body is absent or damaged in CAS, the revision row remains intact (revisions are never deleted or renumbered when bodies disappear), and read surfaces report `body_status = "unavailable"` while direct byte reads refuse cleanly (preserving the integrity rule in `AGENTS.md`).

### 7.3 Authorized erasure (`capture-erasure-v1`)

Authorized Capture erasure (`CaptureErasureRecord`, `erasure: authorized_by_rule`) destroys CAS body bytes while retaining the Capture envelope, `capture_digest`, `commitment.digest`, landing record, and erasure record (who, when, why, rule pin):

1. **No renumbering and no history rewriting:** Erasing a body does **not** delete observations, collapse adjacent revisions, renumber `rev_no`, or turn an `observed_bytes` entry into `confirmed_absent`.
2. **Explicit erased status:** When joining a revision/observation against the erasure index (`capture_erasure` records by `body_digest` / `capture_digest`), read surfaces report `body_status = "erased"` together with the non-secret erasure attribution (`erased_at`, `erased_by`, `because`, `erasure_rule_digest`), and never attempt to read or reconstruct erased bytes.
3. **Re-observation after erasure:** If the external source later serves the same bytes again (and policy still permits observation), the new observation folds normally under the continuity law; the historical erasure record remains immutable for the earlier erased Capture.

---

## 8. 0.9.0 Implementation Plan and Verification Gates

When implementing this design in 0.9.0:

1. **Exhaust schema and recording additions (closing Gaps 1–6):**
   - Add `source_observation_outcome` event payload (for refused single reads, confirmed exact-target absence, empty glob selections, glob `refused_members`, and per-member timestamps for multi-member acquiring calls) without modifying frozen `SourceReadReceipt` v1, `SourceReadManifest` v1, or run-free `ACQUIRED_MEMBERS_BODY_V1` wire formats.
   - Emit `source_read` / `source_observation_outcome` from native workspace `ReadNode(source_id=...)` binding (`bind_governed_source_inputs`), with deterministic fallback recovery for pre-0.9.0 runs.
2. **Journal index schema v17:** Add `source_observations`, `source_revisions`, and `source_history_progress` to `src/cruxible_core/exhaust/journal_index.py`, with incremental catch-up and full cold-rebuild support.
3. **Served read surface:** Expose bounded, keyset-paginated read endpoints and SDK methods (`source history` / `source revisions`) respecting C14 `can_read_restricted` redaction and `body_status` (`available` | `not_materialized` | `erased` | `unavailable`).
4. **Required 0.9.0 verification tests:**
   - Exact replay of Trace A (`A, A, B (held), B, A` -> 5 observations, revisions `[1, 1, 2, 2, 3]`, 2 CAS bodies, 0 ledger generations / governed artifacts).
   - Continuity and read-gap tests (Traces B, C, D: `confirmed_absent` vs. `unknown_gap`, wildcard omission non-absence, unreadable wildcard member `unknown_gap`).
   - Out-of-order concurrent arrival and cold-rebuild byte-identity tests (delete `journal_index.sqlite` -> rebuild -> identical `obs_digest` and `rev_no`).
   - Erasure and `never_materialize` stability tests (no renumbering, `body_status` accuracy) plus C14 restricted-access redaction tests.
   - Two-size scale guard in `tests/test_scale` proving O(1) incremental maintenance per observation at 1x vs. 10x instance size.
