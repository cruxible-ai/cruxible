# Changelog

## Unreleased

Every user-visible fix or feature adds its entry here in the same change
that lands it; entries move under a version heading when the release is
tagged. Work items for these changes live on the active release line in
the project's own state instance.

## [0.8.6] - 2027-01-01

Linear cold replay and 17-21x faster portable world snapshot packing and
verification on large histories, with lower peak memory. No stored format,
API, CLI, MCP or SDK surface changed, and existing instances need no compiler
upgrade.

### Changed

- **O(changed) cold replay and proposal evaluation.** Cold replay (recovery
  without a checkpoint and offline snapshot verification) now carries verified
  Git deltas on immutable `SnapshotTree` roots, resolves cold acceptance-law
  inputs and statement slots by exact references instead of scanning all live
  `CanonicalRows` per generation, and updates reverse dependency and
  claim-subject memberships via path-copying `PathBuckets` without rebuilding
  shared target buckets. On a 987-generation, 10,254-Claim history, mean
  `evaluate_proposal_tree` time fell from 1,542 ms to 31 ms (49x faster).
- **Single-replay snapshot packing with no throwaway projection builds.**
  `pack_local_world_snapshot` now verifies emitted archive members and manifest
  bytes against one genesis-rooted replay without assembling throwaway serving
  projections, batches generation note object writes, and avoids durability
  fsync barriers on disposable scratch bodies. On the 987-generation,
  10,254-Claim history, packing fell from 57m 23s to 2m 41s (21.4x faster,
  byte-for-byte identical archive, peak RAM from >2.5 GiB to ~1.0 GiB).
- **Bounded streaming offline Git inventory checks.** Standalone snapshot
  verification streams unique Git objects one at a time while preserving full
  mode, size, private-key, and superseded-blob inspection. Standalone
  verification on the 987-generation history fell from 28m 40s to 1m 36s
  (17.8x faster, peak RAM from 2,231 MiB to 977 MiB).
- **Public incremental replay exports.** `proposals` now exports `SnapshotTree`,
  `EvaluatedTreeState`, and `build_tree_state` alongside `evaluate_proposal_tree`
  so external offline verifiers can carry verified deltas without a serving
  projection.

## [0.8.5] - 2026-12-26

Substantially lower daemon memory usage across instance open, warm reads and
cold fallback reads. No stored format, API, CLI, MCP or SDK surface changed,
and existing instances need no compiler upgrade.

### Changed

- **Lower steady and peak daemon RAM.** On a 10,000-Claim, 843-generation
  instance (macOS ARM64, CPython 3.12), warm SQLite-served footprint fell by
  44% at `open` (646 → 359 MiB, peak 853 → 359 MiB), 55% after `orient` and
  `next` (853 → 386 MiB), and 57% after 200 `get` calls (1,190 → 516 MiB),
  with equal or faster response times. On the cold fallback path, `next`
  steady footprint fell by 28% (2,839 → 2,035 MiB) and peak fell by 28%
  (3,309 → 2,368 MiB), with flat wall time. Cold fallback `orient` re-parses
  more Claims under the tighter cache budget (+7 s on a repeated cold
  `orient`), while warm `orient` serves from SQLite in under 50 ms.
- **Streamed replay-checkpoint verification at open.** Opening an instance
  streams historical change-set records in bounded batches while verifying a
  saved replay checkpoint instead of materializing the full prefix in memory,
  retaining only the checkpoint head.
- **Compact retention for settled proposals.** Settled proposal candidates
  keep compact review summaries rather than holding full parsed change-set
  trees in memory for the life of the daemon, loading full detail from the
  stored candidate record on demand.
- **Shared, bounded parse and request caches.** Claim, Capture and change-set
  readers share bounded exact-byte parse caches with weak secondary lookups
  and compact verified-member bindings; per-request parse caches are capped
  at 64 MiB and suspended during projection rebuilds; Git tree, slot and
  per-instance caches use tighter byte bounds; and immutable contract models
  store seal state on the model rather than in a global registry.

## [0.8.4] - 2026-12-22

Ask `next` about one item, get a faster full `next`, and erase evidence safely
while runs are active. Existing instances need no compiler upgrade.

### Added

- **Ask `next` about one Subject or Claim:** `cruxible next REF`,
  `cx.next(ref=...)`, `cruxible_next(ref=...)` in MCP, or `ref` on the HTTP
  `next` route. It returns the rows of the full list that name that Subject or
  Claim, including other Claims that went stale because of it, and scans only
  the files it cites and the files holding registered projection blocks. Open
  proposals that would change it, and unregistered blocks in unrelated files,
  appear only in the full `next`.
- **`visible: "all"` for saved queries:** also returns contradicted, uncovered
  and unresolved Claims. The default stays `"current"`, and the stored query
  format is unchanged.

### Changed

- **Faster full `next`:** the client no longer sends the contents of cited files
  that have not changed. It sends their hash, which the daemon checks against
  its own record. A file that is unchanged for all its live citations is not
  scanned, so `next` no longer warns that its cited text appears twice or that
  the scan budget ran out before reaching it. Changed files may be checked more
  fully than before, never less. Older clients and daemons keep working with the
  full scan.

### Fixed

- **Erasing a Capture and saving one now take turns.** A run could save the same
  bytes while an admin was erasing them. Runs and Lines no longer need to be
  paused while erasing.
- **Erasing keeps bytes that a run read directly.** The erase check now counts
  registered workspace and snapshot files that a run read as inputs, so an erase
  can no longer remove what that run needs for replay.
- **A failed file scan names every affected Claim.** The combined `next` row
  named only the first one.

### Documentation

- Added guidance on modeling Pair Subjects to the docs and agent skills.

## [0.8.3] - 2026-12-21

A security release. Upgrade from any 0.8.x version, and upgrade
`cruxible-provider-runtime` to 0.7.1 and `cruxible-provider-web` to 0.7.3 with
it. Existing instances need no compiler upgrade.

### Security

- **Approvals are verified before anything changes.** Approving or activating a
  proposal behind the head now checks the signature, signer and reviewed digest
  before it is moved to the head. If moving it changes its contents, it needs a
  fresh review.
- **Capture erasure** requires the Capture's own erasure authority and refuses
  records, Documents, Provider code and bodies another Capture must keep,
  including uncited Captures from runs. It also refuses when the run journal is
  missing or has lost records. Known gap: a run can record the same bytes while
  they are being erased, so pause runs and Lines before erasing.
- **Ledger mirrors** accept SSH and HTTPS remotes only, without redirects or
  hooks. `CRUXIBLE_MIRROR_TOKEN` is sent only to the repository named in
  `CRUXIBLE_MIRROR_TOKEN_URL`.
- **Read-only SQL** limits result values, temporary storage and concurrent
  queries, and refuses `EXPLAIN`. Large sorts can still use more memory than the
  temporary storage limit.
- **Event streams** recheck the reader's credential and principal, close when
  either is revoked, and are limited in number.
- **Instance policy changes need `admin`**, including the approval policy and
  the Procedure runtime policy. Replacing another principal's key needs
  recovery authority.
- **Cloud commands** require HTTPS for remote servers, check the device login
  address, and let `cruxible pull` verify a snapshot against a trust root or
  SHA-256 you supply.
- **Explicit evidence allowlists are strict.** A ClaimType that names its
  CaptureContracts no longer also admits the output of any Procedure. ClaimTypes
  already accepted keep their stored rules.
- Request bodies are bounded, and permissions are checked before they are read.
  Capture upload parts are the exception: up to 512 KiB is read first.
- New WebAuthn approvals must use low-S signatures.

### Changed

- `proposal review` marks file quotes the daemon could not verify as asserted by
  the proposer.
- The MCP tool list is about 45 KB instead of 630 KB.
- CLI `--json` output always carries full Claim IDs, and errors under `--json`
  are JSON.
- `kit build` records kits that own the Subject kinds a kit requires. Install,
  upgrade and remove keep those kinds available to the kits that depend on them.
  Removing a kit is refused when Contracts that stay behind still need its kinds,
  which now applies to the security kit. A pending kit change that retires a kind
  must be submitted again if other changes were accepted first.
- New scalar `decimal` fields are refused, because their fractional values could
  not be written. Existing fields still work.
- Hosted deployments can register an isolated executor for provider code. Local
  installs behave as before.

### Fixed

- Provider runs on macOS no longer fail when `/usr/sbin` is missing from the
  daemon's `PATH`, and failed runs report the cause.
- A missing or damaged stored body no longer breaks `next`, coverage or audit.
  A physically damaged history index is rebuilt at startup.
- `orient` lists principals, policies, runbooks and running work.
- Concurrent `hook check` calls no longer move the event cursor backwards.

## [0.8.2] - 2026-12-19

### Added

- **Cruxible Cloud CLI & portable world snapshots:** added `cruxible login`,
  `cruxible deploy`, and `cruxible pull --at G` with device-grant session
  persistence (`~/.cruxible/cloud/sessions.json`), verified portable world
  snapshot pack/unpack, and `CruxibleCloudClient`.
- **Bounded daemon event stream, active hooks & multi-harness support:** added
  the persisted SQLite instance event ring (`GET /api/v1/instances/{id}/events`
  JSON polling and SSE streaming), `cruxible watch`, `cruxible hook check`,
  `cruxible hook install --active --harness claude|codex|gemini|antigravity`,
  and `--format text|gemini|antigravity|cursor|copilot|cline` envelopes on
  `hook session-start` and `hook check`.
- **Kit preview & ecosystem compatibility:** added kit preview (`cruxible kit
  preview`) and cross-repo kit compatibility checks.
- **Bounded historical projection builds gate:** defaulted evicted historical
  projection builds to fail closed (`allow_historical_build=False`), requiring
  explicit `instance.historical_read(coordinate)` opt-in audited by AST
  guardrails (`test_historical_projection_gate.py`).

### Changed

- **Bundled Console repin & security bump:** pinned `scripts/console_release.json`
  to `cruxible-ai/cruxible-app` `ec6b79d70be0` (`react-router-dom` `7.18.8`,
  `vite` `6.4.6`, zero production `pnpm audit` advisories, OpenAPI repinned to
  `0.8.2`).

### Fixed

- **Evicted-generation `ProcedureRun` OOM & historical read parity:** removed
  unbounded historical projection rebuilds when loading runs and added explicit
  `historical_read` scoping to `service_evaluate_playbill_claim_verdict` (`--at`)
  and `service_playbill_floor_delta`.
- **SDK, CLI & daemon papercuts:** aligned `tx.put` file-citation preflight
  policy checks, auto-resolved observe-only `post_inbox` targets, fixed
  `cruxible server install-service` virtualenv detection, matched
  `own_words_admits_workspace_file` predicates consistently, and ensured
  `login`, `deploy`, `pull`, and `hook check` pass the CLI workspace gate.

### Documentation

- Clarified that only the latest released minor line receives security fixes.
  Documented the compiler revisions a current daemon can serve and clarified
  which observations count toward prediction settlement.
- Updated the data and network inventory for the local console, Cloud CLI
  traffic, hook cursors, provider traffic, security kit disclosures and MCP
  permissions.

## [0.8.1] - 2026-12-17

### Added

- **Model-first SDK selectors & symmetry guardrail:** accepted `Model`, `(Model, "field")`,
  `(Ref, "field")`, and read `(SubjectInstance, "field")` selectors across
  `tx.migrate_claim_type` (with opt-in `from_model=` successor inference preserving
  `Field(ordered=True)` and model classes in `allowed_subject_kinds`),
  `tx.retire_claim_type`, `cx.query`, `cx.orient`, `cx.duplicates`, `cx.audit`,
  `cx.set`/`cx.add`/`cx.note`/`cx.link`/`cx.rebind`/`cx.repin`/`cx.retire`,
  single-ClaimType `Read(...)`, `based_on`, and explicit Mandate scopes in `tx.stage`,
  `tx.renew_mandate`, and `Pipeline.plan`, enforced by a fail-closed AST, runtime,
  `mypy`, and `pyright` guardrail.
- **Per-field citations on `tx.put`:** added validated `cite_by_field=` with explicit
  `None` suppression, atomic rollback on unknown fields, and deterministic fallback to
  `cite=`.
- **Authored-key projection on `cx.state_input(model=...)`:** exposed authored keys (`id`
  and `Field(key=True)`, including composite keys under narrowed `fields=`) alongside
  canonical `subject_id` across fixtures, `pipe.test`, live `line.run()`, and replay.
- **Additive compressed `playbill-terminal-*` CAS formats:** compressed `>4 KiB` terminal
  CAS payloads (`cruxible-z1`) with stored-byte hashing, bounded decompression caps, and
  all frozen uncompressed decoders preserved unchanged.

### Changed

- **Batched `tx.stage` schema reads:** replaced serial `O(N)` `POST /get` loops during
  pipeline staging with coordinate-pinned `get_batch(allow_missing=True)` chunking and
  pending-definition overlay.
- **Skills & SDK reference polish:** updated bundled skills, `plugins/cruxible/skills/`,
  `packages/cruxible-client/README.md`, and root `README.md` for model-first selectors,
  `cite_by_field`, delta-only `Emit`, `pipe.test` truth-table assertions, `cite(match=)`,
  `cx.next`, and `cx.line(...).run()`, removing obsolete `hasattr(feed, "json")` fallbacks.

### Fixed

- **Custom `Field(predicate=...)` alias resolution:** fixed aliased `(Ref, "field")`
  resolution across `rebind`, `repin`, and `based_on` to match `attest`.
- **Normalized `QueryDefinition` identity hints:** emitted deterministic `nearest:` repair
  suggestions on PascalCase / malformed `QueryDefinition` names and invalid `identity.kind`
  without silently rewriting identity.

## [0.8.0] - 2026-12-17

### Added

- **Unified declarative pipeline staging (`Compiler Rev 79`, `pipeline-code-staging`):**
  `tx.stage(pipe, ...)` and `cruxible pipeline stage|plan|test|replay` bundle reducer code
  (`.py` or `.whl`), `Procedure`, `Line`, and `ProcedureMandate` succession atomically in
  one governed proposal, replacing the legacy `provider publish` lane; includes
  `pipe.test(..., from_run=...)`, `pipe.write_types(cx)`, `cx.replay(run_id)`, and
  `cx.run_source_captures(run_id)`.
- **Governed `cruxible next` work leases & delta reads:** added `next claim|renew|release`
  (CLI, SDK, and MCP) with bounded lease ownership, `cruxible next --delta <digest>`,
  incremental `next/facts` tracking, and `PROJECTION_STORAGE_SCHEMA_VERSION = 52`.
- **Evidence-only proposal review & source-summary disclosure:** added
  `cruxible proposal review --evidence-only`, bounded review paging with citation/excerpt
  hoisting, and explicit source-summary disclosure guards.
- **SDK & CLI ergonomics:** unified `cite(...)` (including `match=`, `lines=`, `section=`,
  and external `/abs/path` snapshotting), `Field(revision_evidence="accumulate")`,
  `tx.update(..., keep_citations=True)`, `tx.add_member`/`tx.remove_member`,
  `tx.migrate_claim_type`/`tx.retire_claim_type`, `cx.list` auto-pagination up to 5,000,
  `cruxible query KIND --limit 5000`, compact single-line CLI `--json` with automatic
  `.cruxible/inspect/` export for heavy payloads, and slimmed bundled skills + docs.

### Changed

- **Bounded historical reads & storage cutover:** retired legacy pre-MVCC piece stacks and
  dormant curation detectors; bounded historical `--at` projection builds with explicit
  eviction and HTTP 503 backpressure instead of unbounded memory growth; pinned Console
  compatibility to `cruxible-app` `642d34719c2e`.

### Fixed

- **Self-healing derived-cache upgrades across `PROJECTION_STORAGE_SCHEMA_VERSION` bumps:**
  startup recovery (`_repair_serving`) now recognizes canonical prior-release
  `ServingManifestV2` (and legacy v1) pointers of the same instance as obsolete
  derived caches and republishes `serving.json` automatically without manual
  `projections/` cleanup, while continuing to fail closed on corrupt,
  non-canonical, symlinked, foreign-instance, or future-version pointers.
  `prune_review_projection` and `cached_review_candidates` also skip stale
  `proposal-review.sqlite3` schemas during startup housekeeping.

## [0.7.2] - 2026-12-09

### Added

- **Roles, mandates, and declarative pipeline defaults:** newly created
  `ClaimType`s default `ClaimPrecedence.revisable_by_procedures` to all four
  roles (`normative`, `environment_binding`, `observation`, `derivation`) while
  keeping existing stored `cruxible-claim-type-v11` envelopes and digests
  unchanged (`dd-roles-and-mandates-over-normative-gate`); `cx.pipeline(...)`
  defaults targets to `"observation"` and fails fast on normative-only targets
  unless `role="normative"` is passed; `held_disagrees` summaries report both
  held and incoming roles (redacted on restricted runs).
- **`procedure_output` capture contract family & pipeline inputs/holds:** added
  `"procedure_output"` to `CaptureContractFamily` and default evidence policies
  so pipeline authoring no longer rewrites target `ClaimType`s; added bounded
  glob `cx.files_input(...)` and `cx.file_input(..., optional=True)` inputs;
  added per-item reducer `holds` routing to the Line inbox with `cx.inbox_ack`
  and `cx.inbox_dismiss`.
- **Mandate lifecycle, same-tx repin, and typed path-addressable refusals:**
  allowed same-transaction `ClaimType` + `ProcedureMandate` repin, required
  explicit `expires`/`expires_at` on Mandate renewals, simplified
  `ProcedureMandateInput(retire=True)` lowering with `tx.renew_mandate(...)` /
  `tx.retire_mandate(...)` / `allow_create=`, made `submit()` fail closed on
  unknown status, clamped `mandate_expiring` lead times, and exposed structured
  `cruxible.*` path-addressable refusals.
- **In-place additive pipeline provider upgrades & offline wheelhouses:**
  `cruxible provider publish` and `pipe.publish_provider(...)` now pin `uv`
  interpreters with `--python sys.executable`, support `--wheelhouse`,
  `--capability NAME@N`, and bare `--only NAME`, stage additive `@N+1`
  contracts/capabilities under governance, preserve fitting provider builds on
  `carry_lines=True`, and default carried Mandates to `propose`.
- **Rebind, proposal rejection hooks, and compact read/floor UX:** extended
  bulk `tx.rebind(from_capture=...)` across workspace, section, and snapshot
  evidence and coalesced disjoint same-Claim rebinds; added optional rejection
  and withdrawal `reason_code` with incrementally maintained counts on proposal
  review; added `cruxible files propose` path resolution, `citation_id` on
  `GetCaptureEvidence`, `proof-full` detail, compact `GetProcedureRunCard` and
  `line run --json` (`--full`), restricted `floor/.ignore` and `.txt` sidecars,
  `GET_SUMMARY_TEXT_MAX_CHARS = 2048`, streamed/ranged `get --raw`, and `--at`
  on `GetSubjectCard.next` (with v0.7.1 wire compatibility preserved via opt-in
  `?extended=true` and `?include_unregistered_cited=true`).

### Performance & Reliability

- **Bounded O(changed)/O(page) hot paths and storage dedup:** eliminated
  quadratic scans in `coverage.resolve`, paginated unfiltered `query` and
  unobserved `next` sources before binding/materialization, indexed accepted
  history reads without `ChangeSet` rescans, deduplicated `next/facts` citation
  values, copy-on-write provider raw locks, and live snapshot Capture envelopes,
  and added six deterministic `dev.law` CI and AST checks (including `uv`
  interpreter pinning and no hot-read `parse_change_set_record`).
- **CI wheelhouse provisioning retry:** added transient TLS/network/5xx retry
  with exponential backoff in `scripts/provision_provider_wheelhouse.py`.

## [0.7.1] - 2026-12-07

### Fixed

- **Pre-revision-76 auto-source lowering:** `doc_writes.write_workspace` no
  longer emits automatic `WriteSourceRegistration` payloads on instances whose
  accepted head uses a shipped compiler prior to revision 76 (`73`, `74`, or
  `75`). Workspace-file citations and `tx.note()` writes keep working without
  forcing `cruxible compiler upgrade`, preserving local portable
  `.cruxible/files.yaml` cataloging for newly cited or edited files while
  keeping explicit revision-76+ requests (`cruxible source add`,
  `snapshot=True`, caller-supplied `WriteRequest.sources`) rejected with
  `cruxible.authoring.source_requires_compiler_upgrade`. Admission state is
  cached per client and instance keyed by accepted head `git_oid`, so live
  clients refresh immediately after a governed compiler upgrade.
- **`TxRefusalError` local refusal wrapping:** pass `WriteRefusalError.detail`
  (and return `self.detail` from `TxRefusalError.message`) when wrapping local
  refusals (`outcome=None`) so error codes and repair lines are not duplicated.
- **Strict MkDocs documentation build and upgrading guide:** rewrote 1808
  legacy relative links in `docs/advanced-sdk.md` (and updated four stale 0.5.0
  freshness anchors to 0.6.0) so `mkdocs build --strict` exits 0 with zero
  warnings; updated `docs/upgrading.md` to cover compiler revisions 75
  (`provider-credentials`), 76 (`source-registry`), and 77
  (`grouped-claims-terminal`, genesis default) plus the two-minor deprecation
  notice policy.

### Added

- **Compiler revision lifecycle ledger and CI guardrails:** added append-only
  `tests/test_guardrails/compiler_revision_lifecycle.json` (pinning revisions
  73 through 77) and `tests/test_guardrails/test_compiler_deprecation_rules.py`
  enforcing digest/doc lockstep, the minimum two-minor deprecation notice
  window (`dd-compiler-deprecation-window-2-minors-2026-12-07`) with two-way
  removal lockstep and anti-backdating against `origin/main`, direct upgrade
  edges and executed upgrades to `CURRENT_COMPILER`, the cross-revision
  non-forcing behavioral matrix (`73` through `77`), and opt-in gating symmetry.
- **CLI startup and `server stop --socket` polish:** local Unix-socket CLI
  commands (`orient`, `next`, `get`, and related verbs) reuse
  `startup_progress` inspection on `FileNotFoundError` / `ConnectionRefusedError`
  (and in `no_daemon_message`) to report `Daemon is starting (pid ...), not hung`
  instead of suggesting `cruxible server start`; passing `--socket` to
  `cruxible server stop` emits a clear usage hint pointing to
  `cruxible --server-socket PATH server stop` (or `CRUXIBLE_SERVER_SOCKET`).

## [0.7.0] - 2026-12-07

### Added

- **Governed source registry and `SnapshotEvidence` (compiler revision 76):**
  added the `SourceRegistration` ledger artifact for workspace and external
  sources, the `cruxible source` CLI (`add` with atomic multi-path registration
  and `--id`, `list`, `show`, `sync`, `export`, `retire`), SDK `cx.sources`
  handles (`add_many`), floor `sources/` views, 16 MiB chunked CAS uploads,
  `SnapshotEvidence` with incremental snapshot drift and Cloud root semantics
  in `next`, atomic source writes, and provenance-preserving snapshot erasure.
- **Pre-approval blast radius and downstream dependency inspection:** added a
  bounded O(affected) SQLite blast-radius engine surfacing downstream
  `based_on` impact on `WriteOutcome` and `ProposalReview` before approval,
  along with `cruxible get <ref> --detail dependents` across Claim, Subject,
  and `kind/id#field` reads (bounded by default to 50 nodes and 10 levels, with
  C14 withholding).
- **Provider and Line secret bindings (compiler revision 75):** added secret
  slot contracts and admission binding laws for Providers and Lines, local
  `cruxible secret` CLI custody resolution, slot-keyed child delivery, review
  cards, and SDK/direct-run secret inputs.
- **File-level reverse citation lookup (`cruxible backlinks --file PATH`):**
  added O(1)-indexed file backlinks backed by a maintained
  `live_file_citations` projection table (schema v42) across CLI, SDK, and MCP,
  with C14 redaction and cursor/`--at`-pinned source resolution.
- **Native incremental `floor/changes/INDEX` and floor format v7:** floor
  exports now emit a newest-first, bounded (25 generations) 5-column TSV
  `changes/INDEX` with human-readable `kind/id#field` refs and rationales, and
  split per-file SHA-256 inventories into sibling `checksums.json` (keeping
  `manifest.json` under 1 KB even at hundreds of Subjects) with checksum
  validation and interrupted-commit recovery.
- **Human-readable `kind/id#field` slot references across verbs:** `get`
  (`summary`, `why`, `history`, `dependents`), `next`, writes, and
  `changes/INDEX` now accept and display `kind/id#field` slot references
  alongside 12-hex Claim handles.
- **Scope-backed evidence guidance for negative Claims:** documented
  scope-backed Capture patterns for negative and reachability assertions in
  `docs/evidence-and-admission.md` and `docs/security-walkthrough.md`.
- **Wheel-bundled plain Markdown user and SDK docs:** bundled the 24 tracked
  user Markdown guides under `docs/` plus `packages/cruxible-client/README.md`
  (as `python-sdk.md`) inside the `cruxible` wheel and sdist as plain `.md`
  files (validated by a Hatch build hook so `docs/dev/` and non-regular files
  never ship) and surfaced their local directory and Python SDK reference paths
  in `cruxible orient` and `cruxible skills install` for direct `rg`/`grep`
  lookup without dumping whole files into agent context.
- **Same-write Subject creation and Note linking:** `AboutChange.subjects`,
  `NoteAuthoringPayload.about_creations`, and `tx.note(...)` now link newly
  created minted or keyed Subjects to a Note in one atomic write, including
  Subjects referenced only by a Note.
- **Typed `Subject` models, `cite()`, atomic `cx.tx`, and `.cruxible/schema.py`
  stubs:** added plain typed `Subject` subclasses (`Ref[K]`, `ref`,
  `Field(..., contracts=)` with unversioned contract validation, optional scalar
  defaults, and parent `kind` inheritance), plain-value `cx.get` and `cx.list`
  reads, the unified `cite()` evidence constructor (including
  `FileEvidence(whole=True)` preserving live `WorkspaceSourceSpec` and automatic
  CAS snapshotting for external paths), atomic `with cx.tx(because=...) as tx:`
  writes (`tx.schema`, `tx.put`, `tx.update`, `tx.retire`, `tx.note`, batched
  `tx.rebind` with `claims_rebound` accounting, additive `RepinChange` +
  `tx.repin` with `claims_repinned` / `WriteRequest.workspace_observation` /
  `WriteOutcome.required_workspace_sources`, and `tx.stage` for single-tx
  automation registration and succession), pure `ChangeSetDraft.merge()`, and
  generated `.cruxible/schema.py` stubs with `*Patch` and `*Row` `TypedDict`s
  (with collision prevention).
- **Bounded recursive `**` globs in `workspace.files@1`:** added strictly
  no-follow NFA traversal with `MAX_GLOB_DEPTH = 32`, global scan bounds,
  protected-path exclusions, per-file invocation receipts, and root-binding
  containment checks across runs.
- **Safe classified batch-repin (`cx.repin` / `tx.repin` / `cruxible repin`):**
  added a governed batch-repin verb across service, HTTP route, SDK (standalone
  and inside atomic `cx.tx`), and CLI that classifies upstream changes against
  exact pinned historical Claim revisions (meaning and value, including enum
  member semantics, role, qualifier, and effective intervals), enforces
  per-Claim eligibility and `based-on`-only pin updates, checks each repinned
  Claim's own evidence and version-bound attestation support without silent
  rebinds, and traverses indexed reverse `based-on` edges in topological order
  with diamond deduplication, cycle refusal, and a 500-change atomic limit.
- **Typed `FileEvidence` selector factories and multi-citation writes:** added
  `FileEvidence.from_lines(path, start, end)` and
  `FileEvidence.from_anchor(path, quote)` with static constructor overloads so
  bare `FileEvidence(file=...)` fails type checking, and allowed passing a
  sequence of independent primary citations (`evidence=[...]`) in one write.
- **End-to-end single-valued `list<T>` collection Claims:** extended
  `ClaimValue`, `.cruxible/schema.py`, `cx.tx` writes, batched `WriteChange`,
  and schema-aware CLI `set` to carry typed collection literals while refusing
  lists on scalar `cardinality="one"` fields, preserving `cardinality="many"`
  expansion, and keeping ordinary strings starting with `[` as strings.
- **Declarative pipelines, `fn=` inference, `pipe.test()`, and governed
  automation succession:** added `cx.pipeline(..., fn=...)` with non-evaluating
  AST and module-scoped output inference (`ForwardRef`, `Field(predicate=...)`,
  `Sequence[PipelineTarget]`), local dry-run testing via `pipe.test()` with JSON
  row validation against contracts, `cx.file_input(...)`, `cx.source_input(...)`,
  `cx.state_input(..., model=..., field=...)`, `tx.stage(...)` with stale-preview
  guards and `mandate="none"` retirement, `ChangeSetDraft.preview()`,
  `cx.automation(name).succeed(...)`, and Mandate renewal across the SDK and
  server, synthesizing Contracts, CaptureContracts, pure Capabilities, refusals,
  ClaimType evidence rules, and Procedures pinned to one accepted coordinate
  with single-pass local plus daemon preflight and atomic Line carry-over.
- **Atomic grouped-target `ClaimsStep` and multi-output pipelines (compiler
  revision 77, graph format 9):** extended `ClaimsNode` and `ClaimsStep` with
  named target `groups` expanded into one atomic terminal delivery under one
  live Mandate, with cross-group conflict refusal, shared Subject creation
  deduplication, and multi-output `cx.pipeline(..., outputs={...})` support.
- **Typed `GateOutcome` contract and declared domain refusal preservation:**
  added `GateOutcome` (`cruxible-gate-outcome-v1`) with closed four-state
  verdicts (`settled`, `no_changes`, `review_required`, `operational_failure`)
  across Procedure runs, Line dispatches, and Runbook runs, preserving declared
  provider refusals, affected identities, repair hints, partial settled
  coordinates, and pending proposals with C14 read-time redaction.
- **Line input obligation lifecycle, bounded backfill, and O(delta) steady
  state:** added explicit bounded backfill (`LineEvaluateRequest.backfill` /
  `--backfill`), indexed obligation states (`pending`, `proposal_open`,
  `review_required`, `failed`, `settled`, `no_changes`, `reviewed`, `closed`)
  in `LineDispatchStore`, cursor-driven O(delta) proposal reconciliation,
  explicit reviewed disposition (`--resolve --because`), and bounded obligation
  summaries in `cruxible next`.
- **Typed `source_input` admission bridge and `state_input` reuse:** added
  `POST /{instance_id}/sources/{source_id}/admit-capture`,
  `CruxibleClient.admit_source_capture`, and `cx.admit_source_capture(...)`
  for governed workspace, snapshot, and remote `SourceRegistration` admission,
  wired governed source captures and direct `capture<K>` inputs into Procedure
  and Line admission, and enabled data-only baseline Claim updates via
  `state_input` without rebuilding or re-approving pipelines.
- **Single-WAL temporal MVCC projection database and schema v44 interning:**
  consolidated per-generation projection snapshots into one WAL-backed temporal
  MVCC SQLite database with `WITHOUT ROWID` tables, partial literal storage, and
  alias-only vocabulary interning.
- **v4 shared Python runtime seal and provider environment GC:** adopted the v4
  shared Python runtime seal in core (used for new materializations on macOS;
  off macOS core continues materializing seal v3 with copy link mode to avoid
  Linux standalone-Python symlink prefix fallback and ext4 hardlinks, while
  verifying V2/V3/V4 seals everywhere) with operator-reload venv symlink
  preservation and loader closure checks, plus safe mark-sweep GC for provider
  environments and custody with in-flight environment pinning and bounded
  settlement cleanup.
- **CLI discovery, flags, and batch read additions:** added `cruxible line
  list`, grouped root `cruxible --help` sections, CLI command aliases and inline
  JSON input support, `provider publish --yes --json`,
  `GetBatchRequest.allow_missing`, and ISO/UTC timestamps with millisecond
  latency on daemon HTTP access logs.
- **Floor ripgrep ignore and payload bounds:** added floor `.ignore`
  generation, a retained-citation cap, and physical string byte bounds.

### Changed

- **Primary `cruxible_client` surface tightened to 18 exports:** moved low-level
  authoring, DAG, source, signing, and contract APIs (including
  `ChangeSetDraft`, `cx.change_set(...)` builders, and procedure sequence
  helpers) to `cruxible_client.advanced`, leaving 15 lazy primary exports plus
  `advanced`, `contracts`, and `errors` at top level. Replaced the long SDK
  README with a compact one-page guide in `packages/cruxible-client/README.md`
  and moved the legacy reference to `docs/advanced-sdk.md`. Note: bounded
  read-only `cx.sql` is deferred to `0.7.1` due to SQLite `set_authorizer`
  CTE/`TEMP VIEW` ambiguity.
- **Unified automation authoring on `cx.pipeline` and `tx.stage`:** replaced
  separate gate and pipeline registration flows with `cx.pipeline(...)` plus
  `tx.stage(...)` inside atomic `cx.tx`, keeping `GateOutcome` and `decline()`.
- **`cruxible proposal list` defaults to open proposals:** lists only open
  proposals by default and accepts `--all` to include closed proposals.
- **Storage, ledger, and proposal-review compaction:** compacted finished
  authoring-intent receipts with tightened draft TTL (keeping wire validity),
  retired withdrawn and rejected candidate files to compact locators (checking
  shared proposals under the review lock), lowered `LEDGER_COMPACTION_STRIDE` to
  16, bounded SQLite WAL sizes with `DisposableState` worker DB checkpointing,
  and deduplicated detailed `ProposalReview` member payloads (including explicit
  create/delete dispositions and redaction notices).
- **Compact `cruxible proposal review --json` and `readmit --json` by default:** default JSON
  reviews now omit full change lists, summary groups, and expanded blast
  radius (cutting typical multi-ClaimType succession reviews by >90%) while
  preserving counts, `change_counts`, `definitions`, `candidate_digest`, and
  governance requirements; added `--include-changes`, `--include-groups`,
  `--include-blast-radius`, and `--expand changes|groups|blast-radius|all`
  (and additive `include_changes`/`include_blast_radius` service/HTTP/MCP
  flags). `cruxible proposal readmit --json` likewise emits a compact summary
  by default with `--full` for complete wire payloads.
- **Slimmer, schema-independent core skills:** slimmed all five core `SKILL.md`
  files and shared references into command-minimal, schema-independent
  governance pointers built around `cruxible orient`, `cruxible next`,
  `.cruxible/floor/`, the typed Python SDK (`cruxible python`,
  `.cruxible/schema.py`), ephemeral independent reviewer + compact paged
  `--json --include-changes` workflows, and grepping the bundled `Docs:` folder,
  and refreshed `plugins/cruxible/` mirrors.
- **Inspect-first `next` repairs for `claim_dependency_stale`:** prioritized
  read/inspect repairs before re-pinning and ensured many-valued Claim repair
  commands emit unambiguous 12-hex `CLM-` handles.
- **Same-value citation retention notice:** same-value `set`/`add` keeps
  accumulating citations across sources and now emits a
  `CitationsRetainedWarning` (`cruxible.write.citations_retained`) naming
  retained citations and an accurate `rebind` command.
- **Compact MCP payloads, `WriteOutcome`, and `schema.py` stubs:** compacted
  MCP `content[0].text` and `structuredContent` across `orient`, `get`, `next`,
  `write`, `query`, and default tools (grouping `citation_source_unobserved`,
  compacting multi-source `stale_inputs`, and hoisting drifted `field_ref`),
  compacted bulk `WriteOutcome` text, updated `cruxible stub` help text, and
  generated concise typed `.cruxible/schema.py` stubs directly from accepted
  ClaimTypes.
- **Faster CLI startup and daemon discovery reads:** deferred heavy contract
  and CLI imports and split thin read/backlinks command modules (cutting
  `--help` and read/write CLI cold starts by roughly 5x to 9x), eliminated
  duplicate `GET /version` probes in the CLI and `cruxible python`, scoped
  discovery reads to one projection bind with per-coordinate `QueryVocabulary`
  caching, switched SDK ClaimType lookups to bounded keyed/batched reads with
  accepted-predicate and per-write source caches (avoiding orient scans and 404
  storms), and added a 1-line filter hint when `cruxible query` output is
  truncated.
- **Lower default projection retention:** lowered default retained projection
  generations to 8 with hardened live eviction.
- **0.7.0 skills, plugin, and agent docs refresh:** updated all five core
  skills (`survey`, `create-state`, `automate-state`, `adopt-kit`,
  `review-state`), `plugins/cruxible/` mirrors, `docs/for-ai-agents.md`,
  `docs/documents-and-notes.md`, `docs/evolving-your-vocabulary.md`,
  `docs/lines-and-automation.md`, and `docs/kits.md` to adopt the `0.7.0`
  primary paths (`source add`, `backlinks --file`, `get --detail dependents`,
  `changes/INDEX`, `cruxible python --check`, `cx.tx`, and `cx.pipeline`).
- **Flattened core skills, pipeline guide refresh, and `.cruxible/schema.py`
  quickstart header:** folded core copy-in, data-readiness, compare-and-set,
  governance, and lean-session workflow rules plus canonical snippets directly
  into `create-state`, `automate-state`, and `review-state` skills (refreshed in
  `plugins/cruxible/`), updated `docs/lines-and-automation.md` to
  `cx.pipeline(..., fn=...)`, `*Row` `TypedDict`s, `pipe.test()`,
  `state_input(model=, field=)`, and `tx.stage(...)`, added a 5-line quickstart
  docstring to generated `.cruxible/schema.py` stubs, and tightened the
  one-page SDK guide in `packages/cruxible-client/README.md`.
- **Higher review page size, citation hoisting, and compact `next --json`:**
  raised `ProposalReviewSummary` default page size from `10` to `50` with
  `changes_limit` (`1..200`, CLI `--changes-limit`, implying
  `--include-changes`), hoisted repeated identical `ReviewCitation` entries to
  `citations` (`citation_refs`) and repeated excerpt text (`>= 40` chars) across
  distinct `CAP-` handles to `cited_texts` (`text_ref`) while keeping per-Claim
  handles intact, dropped redundant `accepted_coordinate` / `expected_coordinate`
  fields from `citation_drifted` rows, and made `cruxible next --json` emit
  compact single-line JSON omitting `repair.alternatives` unless `--verbose` is
  passed.
- **Upfront scoped workspace observation on `ApprovalChallenge`:** surfaced
  `required_workspace_sources` on `ApprovalChallenge` (omitted when empty) and
  added batched `source_ids` lookup (`GET /{instance_id}/sources`, max 500) so
  SDK, CLI, and MCP approval clients observe required workspace sources once
  upfront instead of hitting an expected HTTP 409 round-trip (retaining the 409
  fallback retry).
- **Auto-authored `file_input` `CaptureContract`s and `tx.stage` deduplication:**
  `cx.pipeline(...)` now auto-synthesizes missing `cx.file_input(...)`
  `CaptureContract`s (`shape="foreign_span"`, `grade="observed"`) while
  validating and reusing compatible accepted contracts, and repeated
  `tx.stage(...)` calls in one transaction deduplicate shared pipeline
  definitions across parameterized Lines.
- **Direct-commit `--yes` no-op and `query --limit` help:** direct-commit CLI
  commands now accept `--yes` as a harmless no-op (including with `--json`,
  still rejecting `--yes --dry-run`), and `cruxible query --help` notes the
  default `50`, max `5000`, and `--all`.

### Removed

- **Legacy `World` / `.cruxible/world.pyi` Python authoring surface (breaking):**
  removed `cx.world()`, `World`, and `.cruxible/world.pyi` generation in favor
  of plain typed `Subject` models, `.cruxible/schema.py`, atomic
  `cx.tx(because=...)`, and plain-value `cx.get` / `cx.list`. Low-level APIs
  remain available under `cruxible_client.advanced`.
- **Interim `@cx.gate` decorator:** removed during `0.7.0` development after
  unifying gate and pipeline authoring onto `cx.pipeline(...)` and
  `tx.stage(...)` (`GateOutcome` and `decline()` remain unchanged).

### Fixed

- **Carried-over citations preserved across ClaimType succession:** updated
  `claim_citation_commitments` to ignore `claim_type_digest`-only differences
  between a Claim revision and its predecessor so ClaimType succession neither
  hides carried-over citations nor resurrects stale `citation_drifted` rows on
  a subsequent statement-preserving `repin`.
- **Same-transaction `tx.repin` over citation-only `tx.rebind` and detailed
  `rebind_unmatched` refusals:** allowed `tx.repin(...)` in the same `cx.tx`
  when upstream Claims modified in that write are pure citation-only `rebind`
  operations (still refusing value-changing upstream edits), and included the
  offending Claim ID plus dropped vs. replacement `CAP-` handles, roles,
  origins, sources, and `CaptureContract` identities in
  `cruxible.claim.rebind_unmatched`.
- **Empty scalar `tx.update(..., field=None)` no-op:** skipped emitting
  `RetireChange` in `tx.update` when a scalar slot has no live Claim (or was
  freshly created in the same transaction) instead of failing with
  `cruxible.write.nothing_to_retire`.
- **HTTP 409 conflict mapping for stale proposals:** mapped `ProposalStale` and
  `ProposalReadmitRefused` to HTTP 409 before `ProposalAdmissionError` so
  clients distinguish stale-head conflicts from malformed proposals.
- **Concurrent automation definition guards and `Tx` `Ref` safety:** guarded
  concurrent automation definitions across plan, submit, activate, and
  recompile; bound pending `Ref` handles to their owning `Tx` and preserved
  positional minted `Ref` resolution across key restatements; enforced 280-char
  single-line `because=` validation with staged `_docs` rollback; and hardened
  Line option scoping, socket identity checks, and succession options.
- **`RepinChange`, `rebind`, and citation edge cases:** hardened `RepinChange`
  union topological planning, `explicit_origins` refusal indices, repin outcome
  reads, and O(1) `served_claim_value` formatting; flattened tuple
  `SnapshotEvidence` in dry-run writes and rebind keys; fixed mixed snapshot and
  foreign-source citation CAS resolution during `dry_run` while keeping dry-run
  CAS reads side-effect-free; fixed whole-file drift, two-root cache keys, and
  rebind parsing; pointed cross-origin `rebind` repair hints to
  `tx.update(..., cite=...)`; and added `Field(contracts=)` repair hints to
  `ClaimTypeEvidenceRulesRequired`.
- **`cardinality="many"` extraction and `state_input` validation:** supported
  `cardinality="many"` list extraction in `extract` and `claims_terminal` while
  keeping scalar extraction strict and computing list absence from full
  enumeration; validated canonical `state_input` subject IDs and accepted
  compact `QuerySpecInput` envelopes.
- **MVCC projection isolation and scale hardening:** eliminated `LEFT JOIN`
  materializations and connection-pool churn for O(delta) scale, prevented
  spurious MVCC trust invalidation under concurrent read and write, fixed
  isolation, eviction locking, stamp drift, digest seek, and writer exit
  cleanup, and wrapped corrupt-DB bind errors cleanly.
- **Retired authoring origins and macOS Seatbelt compatibility:** allowed
  `lowering_origin` to resolve retired superseded authoring origins, and added
  a Darwin `libproc` fallback when macOS Seatbelt denies setuid `ps`.
- **Offline `provider publish --find-links`:** passed `--no-index` on offline
  `provider publish --find-links` calls so isolated installs do not probe remote
  package indexes.
- **Click 8.0-8.3 compatibility:** avoided runtime subscripting of
  `click.Choice[str]` in CLI option definitions so Click 8.0-8.3 imports
  cleanly without `TypeError`.
- **FastAPI 0.165+ native telemetry compatibility:** explicitly disabled
  FastAPI's default native OpenTelemetry middleware when `FastAPI.__init__`
  accepts `telemetry`, preventing HTTP 500 crashes under `fastapi>=0.165.1`
  with `opentelemetry-api>=1.46.0` on clean wheel installs.
- **Durability, concurrency, and floor integrity hardening:** hardened
  parent-directory fsync durability for provider credentials, snapshot selector
  privacy and erasure provenance, concurrent source edit detection, unambiguous
  multi-path `source add` (`--id` required for explicit IDs), and floor v7
  `checksums.json` digest validation in `floor status` and
  `CoverageMiddleware`.
- **Offline `provider publish --offline` locking and daemon enforcement:**
  local `--runtime-wheel` and `--dependency` wheels now lock as local path
  sources via pruned `[tool.uv] constraint-dependencies`, daemon installs
  enforce `ProviderInstallRequest.offline` fail-closed with actionable
  `cruxible.provider.offline_artifact_missing` diagnostics, and CI pins
  `cruxible-providers` 0.6.0 (`992211bf07`) with mandatory offline tests.
- **`rebind A -> B` onto already-held citations:** fixed lowering and the
  revision-76 Claim law (`_rebind_replaces(..., allow_held=True)`) so dropping
  a drifted citation onto an already-held matching citation lands cleanly as
  `B` while preserving exact coordinate/selector occurrence checks, O(1)
  indexed contract lookups, and revision-76 replay compatibility.
- **Unbounded `based-on` stale detection in `next`:** removed the 50-item /
  32 KiB `DependencyImpactBudgetV1` truncation cap from internal `next`
  stale-dependency tracking and switched `next/facts` (format v23) to per-edge
  `SOURCE` keys so single-leaf updates remain O(1).
- **Multi-ClaimType succession over shared `ProcedureMandate`s:** coalesced
  sibling `ClaimTypeSuccessionMember`s through the multi-root closure builder
  with typed `procedure-mandates/` and `lines/` reference re-pinning, carried
  Mandate revalidation, preserved provenance pins on Claim retirement, acyclic
  provenance-free ordering, `fork_tree` overlays, and executable two-step
  collision repairs.
- **Stale refused Line intent rebase and derive output grade enforcement:**
  authoring preflight now captures slot-binding `RequestRefusedError`s so
  resubmitting a refused Line intent after provider install rebases cleanly to
  head; capture-input derive outputs now enforce `epistemic_grade == "derived"`
  at Line binding, settlement, and direct-run admission with distinct effect vs
  grade diagnostics.
- **Provider publish structured row-Contract discovery and complete offline
  closure diagnostics:** `provider publish` now parses both string and
  structured `ContractRef`/dict `LayoutRecordSet.row` references and traverses
  row Contracts transitively for both accepted and partial `--declares`
  CaptureKinds; offline publish and daemon materialization report the complete
  knowable target-compatible locked closure of missing wheels in one refusal,
  and CI provisions the full locked wheelhouse via
  `scripts/provision_provider_wheelhouse.py`.
- **Canonical Subject reference equality and blank-workspace notes:**
  canonicalized Subject reference lookups and equality across handle spellings,
  and enabled explicit root-heading scaffolding on missing or empty Markdown
  files for notes and sections while preserving misspelled-heading typo refusals
  on populated documents.
- **CLI and authoring parity fixes:** resolved unique abbreviated `AIT-`
  intent prefixes in `authoring submit`, preflighted `--signer-key` custody and
  principal match before side effects in `principal add`, accepted
  `capture_contract` members in generic `ChangeSetInput`, fixed `authoring
  example capability` and `procedure_mandate`, replaced bare `ValueError` on
  protected `.cruxible/` paths with typed refusals, fixed generic cross-origin
  rebind repair hints in `preflight.py`, and tightened CLI discovery repair
  hints.

## [0.6.5] - 2026-12-01

### Added

- **Triggered Runbook and Line failure surfacing in `next`:** Trigger-dispatched
  Line and Trigger-fired Runbook `node_refused` and `budget_exhausted` runs now
  surface in `cruxible next` as `line_run_failed` via an O(1)
  `runbook_steps_by_occurrence` journal index (schema v9).
- **Quiet clean-queue orientation in `cruxible hook session-start`:** emits one
  compact orientation line (instance ID, live Subject kinds, and `queue clean`)
  when an attached workspace has no pending findings, while staying silent when
  unattached, offline, or on timeout.
- **Harness-agnostic agent hook snippet:** added `AGENTS.md`, `CLAUDE.md`, and
  `.cursor/rules/` setup guidance beside the Claude Code hook installer in
  `docs/for-ai-agents.md`.

### Changed

- **`World.where` batch query discoverability:** surfaced
  `w.<kind>.where(...).select(...).run().rows` in generated
  `.cruxible/world.pyi` stub headers and core skills (`create-state`,
  `survey`) to help agents avoid N+1 per-Subject reads.
- **Docs, skills, and packaging polish:** added CLI and MCP install
  prerequisites to all five core skills, synced package, registry, Context7,
  and README positioning descriptions, tightened `docs/quickstart.md` and
  `docs/security-walkthrough.md`, and covered bundled skills in wheel console
  tests.

## [0.6.4] - 2026-11-29

### Fixed

- **Console pin reuse across patch releases:** `cruxible console` now reuses a
  cached Console bundle within the same `0.6.x` minor line when the served
  contract digest matches, avoiding unnecessary rebuilds on patch bumps.

## [0.6.3] - 2026-11-29

### Fixed

- **Lower idle daemon CPU usage:** eliminated idle 1 Hz SQLite writes in the
  background consumer loop and added adaptive backoff in `ConsumerRunner`.
- **macOS `install-service` parity:** `cruxible server install-service` now
  enables `RunAtLoad` and crash `KeepAlive` by default in the generated launchd
  plist, matching Linux `systemd --user` (`enable --now`).
- **Provider runtime base pin:** bumped the required `cruxible-provider-runtime`
  floor to `>=0.6.0` for `@derive` publish.
- **Authoring and orient ergonomics:** `vocabulary.yaml` lowering now auto-sorts
  unique `permitted_roles`, `orient` hints use the public `CaptureContract`
  name, and extracted record claims hint `$item.fields`.
- **Docker wheel packaging:** copied `skills/` into the runtime image builder so
  bundled skills package cleanly in container builds.

## [0.6.2] - 2026-11-28

### Added

- **Wheel-bundled core skills and offline install:** the five core agent skills
  (`survey`, `create-state`, `automate-state`, `adopt-kit`, `review-state`) now
  ship inside the `cruxible` wheel (`cruxible_core/bundled_skills/`).
  `cruxible skills list` inspects bundled and installed kit skills, and
  `cruxible skills install` copies them into `.claude/skills/`,
  `.agents/skills/`, or a custom target directory without network access.
- **MCP Skills extension (SEP-2640):** `cruxible mcp` now advertises
  `io.modelcontextprotocol/skills` and serves core and installed kit skills via
  `skills/list`, `skills/get`, and `skill://` resources over `resources/read`
  with SHA-256 digests.
- **Agent SessionStart hook:** `cruxible hook session-start` emits compact
  state context when an instance has pending work or findings and stays silent
  when clean. `cruxible hook install` installs it into `.claude/settings.json`
  or a custom settings file.
- **Opt-in Survey instant seed graph:** the `survey` skill now includes an
  opt-in typed seed pass that bootstraps a live cited starter graph using the
  0.6 SDK.
- **Multi-line and line-range `FileEvidence`:** cite a single line or line
  range without quoting it via `--evidence-file PATH:LINE` or `PATH:START-END`
  on the CLI, `FileEvidence(file=PATH, lines=N)` or `lines=(START, END)` in the
  SDK, and `{"kind": "file", "file": PATH, "lines": [START, END]}` in MCP or
  YAML writes. The client resolves the lines on disk, checks uniqueness in the
  file, caps ranges at 200 lines / 16 KiB, and anchors the Claim to the exact
  bytes so line shifts above the passage never cause false drift.
- **24h cached PyPI update notice:** interactive CLI invocations check PyPI at
  most once every 24 hours in a detached background refresh and print a single
  stderr notice when a newer release is available. Non-TTY runs and `--json`
  stay silent (`CRUXIBLE_NO_UPDATE_CHECK=1` disables it).

### Changed

- **12-character short handles across human CLI output:** Claim, Capture,
  Note, Proposal, Run, and commit handles render as 12-hex short ids across
  human CLI output while preserving Claim values, commit ranges, and cited
  headings verbatim; `--full-ids` restores full handles and `--json` is
  unchanged.
- **Prose surface polish:** Subject `get` cards now list up to 5 cited
  sections (`cited FILE#Heading`) with a `+N more` summary; `cx.section` and
  `cx.note` default `under=` to a file's single top-level H1 heading when
  omitted; `replace_section` preserves trailing blank-line separation while
  leaving hand-written preceding sections untouched so unrelated appends never
  drift citations.
- **SDK and CLI ergonomics:** `cx.section(under="Heading")` accepts a bare
  string alongside a tuple path; `KindNamespace.list()` raises a clear
  `AttributeError` pointing to `cx.query(...)`; `cx.get(at=...)` pins
  historical reads; empty `detail="notes"` no longer raises `StopIteration`;
  non-TTY change-control refusals print the exact `--commit` repair command.
- **Official MCP Registry publishing:** refreshed `server.json` and wired a
  pinned `mcp-publisher` GitHub OIDC publish job into `publish.yml`.

### Fixed

- **Concurrent-safe `.cruxible/files.yaml` auto-cataloguing:** batched
  idempotent `ensure_catalog_entries()` updates under a file lock prevent lost
  entries and YAML corruption under parallel writers.

## [0.6.1] - 2026-11-25

### Changed

- **Bare registry kit names resolve to the latest semver release:** `cruxible
  kit add security`, `cruxible kit pull security`, and MCP `cruxible_kit_add`
  now resolve bare registry names (without `:VERSION` or `@sha256:...`) by
  listing repository tags and selecting the highest published `MAJOR.MINOR.PATCH`
  release (ignoring non-semver tags such as `latest`), then pinning the pulled
  kit by its manifest digest. Explicit `:VERSION` tags, `@sha256:...` digests,
  local path precedence, and the bundled `base` kit are unchanged.
- **Accurate repository target in tag-list refusals:** HTTP failures while
  listing kit tags now report `REGISTRY/REPOSITORY` without a misleading
  `:latest` suffix.

## [0.6.0] - 2026-11-23

This release cuts the ceremony around routine change: one command sets up an
independent reviewer, one grant settles an observing Line, a pure provider
build moves its Lines in one proposal, and judgments pin the Claims they were
made from.

### Added

- **One-command reviewer bootstrap:** `cruxible init
  --require-independent-approval` no longer needs `--reviewer-key-dir`; the
  reviewer's key custody defaults to the owner's sibling per-user path. The
  text output names the reviewer's `CRUXIBLE_ENV_FILE`; `--json` adds
  `reviewer_principal_id` and `reviewer_private_key_path`. An owner principal
  named `reviewer` is refused when init makes the reviewer.
- **One observation settle grant:** `scope: "observations"` on a
  `procedure_mandate` input, and `cruxible line grant LINE
  --settle-observations`, settle every observation-only ClaimType the Line's
  pinned Procedure writes, pinned at its exact digest, instead of a
  hand-written per-ClaimType matrix (`include_derived` adds derived values). It
  lowers to the existing mandate scope: no stored format change.
- **Pure operations commit `procedure_output` Captures:** a provider operation
  declared `effect: pure` that returns into a CAS-only `procedure_output`
  CaptureContract (as a `@derive` operation does) commits its Capture with a
  CAS source carrying the invocation evidence, instead of refusing as a
  provider protocol violation. A non-pure operation still cannot, and its
  refusal names the shape and the effect.
- **Compiler revision 74 (`based-on-observation-carry`)** is written at
  genesis. Revision 73 (0.5.x) instances open and keep working under revision
  73's laws, report the compiler facet `upgrade_available`, and move forward by
  `cruxible compiler upgrade` along the one edge 73 -> 74.
- **`based-on` Claim pins:** `set` and `add` take `--based-on CLAIM_ID`
  (repeatable; `--clear-based-on` drops them), `write` takes `--based-on`, and
  the SDK (`cx.set`, `cx.add`, `WriteBatch.set`/`add`), the MCP `cruxible_set`
  tool and write files take `based_on`. A judgment pins the exact version of
  each Claim it was made from; revising or retiring that Claim (by `retire` or
  a Procedure's mirror retirement) never retires the judgment, and `next` lists
  it as `claim_dependency_stale` until it is re-pinned, the pin is dropped, or
  it is retired.
- **`based_on` takes `SUBJECT#FIELD`:** beside a `CLM-...` id, `--based-on`,
  write files, the SDK and MCP accept `kind/id#field` (field short or as its
  predicate; Subject by id, alias or key). The write resolves it at its base to
  the field's one live Claim and pins that id; a field holding none refuses
  `cruxible.write.based_on_not_found`, several `cruxible.write.based_on_ambiguous`
  naming each.
- **`cruxible line enable` takes several Lines or a Runbook's:** `line enable
  LINE [LINE ...]` and `--runbook RUNBOOK` (every Line its steps name, after
  those named, each once) enable each in turn with one receipt line per Line
  (enabled, already enabled, or refused with code and repair; `--json`:
  `{"lines": [...]}`), exiting 1 after every Line is tried if any refused. One
  `LINE` alone prints and serializes exactly as before.
- **Mandate validity as a span:** a `procedure_mandate` takes `expires` (`36h`,
  `90d`, `12w`, `1y`, `P90D`, the spelling `line grant --expires` uses) instead
  of `expires_at`, exactly one of the two; `valid_from` may be omitted and
  defaults to the intent's timestamp. Lowering stores concrete UTC instants, so
  kit automation templates no longer need hand-edited dates. An `expires_at`
  not after the defaulted `valid_from` refuses
  `cruxible.authoring.procedure_mandate_window`.
- **Observation settle survives a pure provider build move:** `provider move`
  keeps an observation-only settle grant (terms unchanged) across a Line
  successor that changes only slot bindings, when every moved slot's new
  operation is no wider than the old (capability, effect, declared endpoints,
  `may_truncate`), the grant creates no Subjects and no live condition query
  reads its scope; an enabled Line stays enabled on its successor. The move
  output and `cruxible review` say "retains observation settle on ..."; every
  other carried settle grant says why it demoted. `kit add`, `kit upgrade` and
  Procedure edits still demote.
- **`cruxible provider publish FILE`** builds a provider from one Python file of
  `@derive` operations (`cruxible-provider-runtime` 0.6.0) and installs it: the
  Contracts and CaptureKinds the operations reach come from the instance (and
  `--declares`), the wheel and its lock are built locally and reproducibly, and
  the default version (`0.0.0.devN`) derives from the file, so an edit is a new
  build and an unchanged file the same one. `--runtime-wheel` and
  `--dependency` build and install with local wheels; `--offline` locks from
  the uv cache.
- **`provider install --move` and `provider publish --move`** register the new
  build and move the Lines bound to other builds of the provider onto it in ONE
  proposal (`--only Line:NAME` narrows them): under independent approval,
  iterating on a pure provider is one command and one approval, and an
  observation-only settle grant keeps settle with its Line's enablement.
- **Notes show where you read:** a Subject's `get` card lists the live notes
  about it as section pointers (`file#Heading/Path`, the note's handle and,
  beside the workspace, whether the section moved since it was linked), never
  the prose; `get --detail notes` pages them all with each section's read.
  Floor Subject files list them under `notes:` (renderer v7.2: a client holding
  an older floor is sent the whole floor once). Default `orient` names the
  workspace's catalogued files on a `Files:` line.
- **`cruxible section FILE#Heading/Path`** reads one section of a catalogued
  Markdown file (`FILE#` for the preamble): its own body and the subsections to
  read next; `--json` adds the digest a citation records. A miss names the
  nearest headings.
- **`set`/`add --section FILE#Heading/Path`** cites a section (with
  `--own-words`); with `--section-body TEXT` (`-` reads stdin) the same write
  appends that heading and cites it, so reasoning past a 280-character
  `--because` lands in one step. The `rationale_invalid` refusal names this,
  `w.section(...)`, and the write file's `docs` op.
- **Ordered enums (compiler revision 74):** an enum value may declare
  `ordered: true` (`vocabulary.yaml` beside `enum:`, `ordered_enum[low, high]`,
  `EnumType(members=..., ordered=True)`, `{"kind": "enum", ..., "ordered":
  true}`); its members ascend in rank, lowest first. Values stay stored as
  member strings; `lt`/`lte`/`gt`/`gte` (query, `--where`, `where(severity__gte=
  ...)`, QueryDefinitions) compare by declared rank and `order_by` sorts by it.
  Ordering an unordered enum, comparing two different enums, or naming a
  non-member refuses. An unordered enum keeps its canonical bytes, so no
  existing digest moves; a revision 73 instance refuses `ordered: true`
  (`ordered_enum_requires_compiler_upgrade`) until `cruxible compiler upgrade`.
- **World ergonomics:** `w.section(...)` and `w.note(...)` sit beside
  `w.write(...)` (typed in `world.pyi`); `subject.edit(field=...)` sets fields
  and still chains `.add`/`.retire`; a many-valued field takes a list or tuple
  in `define(...)` and `add(...)` (one added value per item, in order).
- **Composable kit recipes (`cruxible kit adopt`):** kits may ship parameterized
  automation recipes (validated with linear-time regex checks and verified by
  bundle digest). `cruxible kit adopt KIT[:RECIPE] [--param K=V ...] [--dry-run]
  [--yes]` renders the recipe, previews its authority footprint (Lines,
  Triggers, ProcedureMandates, and per-output origins), submits one proposal,
  and prints the exact approval and enable commands.
- **Verified read-only kit scripts (`cruxible kit run`):** kits may ship
  digest-pinned helper scripts (`cruxible kit run KIT:SCRIPT [-- ARGS...]`).
  Before execution, the CLI checks the cached bundle digest against the
  instance receipt, discloses the script path and mode (`readonly_client` or
  `local_inspect`), and runs it without write authority.
- **Atomic `cruxible kit add`:** installing a kit now submits its providers and
  definitions together in one batched proposal, and stages and promotes cached
  kit files atomically with `dir_fd`-anchored symlink protection.
- **Multi-ID `proposal approve` and bare-hex selectors:** `cruxible proposal
  approve ID [ID ...]` approves several proposals in one command (disclosing
  every paged Provider definition before prompting), accepts bare-hex prefixes
  without `PROP-`, and prints compact 12-character proposal IDs in CLI output.
- **Runbook `procedure` fan-out:** a Runbook step may declare
  `{"procedure": "NAME"}` instead of a single Line; preview and execution fan
  out across every enabled Line bound to that Procedure in deterministic order,
  so newly adopted source Lines join the Runbook without editing it.
- **`cruxible write --example`** prints a worked, valid write file (about 20
  lines): a `docs` append, a `create` named by `{"created": label}`, a `set`
  with `file` evidence, `role: "normative"` and `based_on`, and a `set` citing
  the appended section. `--schema` is unchanged; `write --help` names both.
- **`cruxible query NAME --param k=v`** runs the named query NAME: a
  positional name given `--param`, `--budgets` or `--receipt` (and no compact
  option such as `--where` or `--select`) binds as `--name`, instead of
  refusing `cruxible.query.mode_invalid`.
- **`based_on` pins in review:** `proposal review` (text, `--json`, MCP, SDK)
  shows each proposed value's `based_on` Claims with the Subject and field
  each is about (`based on CLM-... kind/id field`), and `get CLM --detail
  proof` prints them as `based on:` lines (in `--json`, `proof.based_on`). The
  disposable review projection moves to format 8 and rebuilds.
- **`based_on=` on typed World writes and same-write pinning:** `draft.set(...)`,
  `draft.add(...)`, `edit.set(...)`, `edit.add(...)`, `subject.set(...)` and
  `subject.add(...)` take `based_on=` (a `CLM-...` id, `kind/id#field`, a
  `ClaimRef`, the `ClaimView`s a field read answers, `draft.pin("field")`, or a
  list of them), and the world stub (`.cruxible/world.pyi`) types it so
  `cruxible python --check` accepts it. Pins can now name Claims written or
  created in the same write batch via `draft.pin("field")` (including key
  fields), `label#field`, or `kind/id#field` for Subjects whose key determines
  their ID; change-set lowering stages Claim members (and ClaimType succession
  re-authored Claims together with their ordinary `based_on` prerequisites) in
  dependency order and refuses cycles (`based_on_cycle`) and self-pins.
- **`cruxible query --no-truncate`** shows every cell whole. A query table
  never cuts its `subject` and `subject_id` columns, whatever their length.
- **Dry runs show `role` and `based_on`:** a write outcome (CLI text, `--json`,
  MCP, SDK) names the role a change was written with when the writer named one
  (`role normative`) and the Claims it rests on (`based on CLM-...`).

### Changed

- **The typed Python SDK is the primary authoring surface.** README, For AI
  agents, the quickstart and the SDK reference now say which surface to use:
  the typed SDK (`cruxible python` with `.cruxible/world.pyi`) whenever an
  agent can run code, MCP for agents without a code environment, and the CLI
  for shell inspection, people and backup. `cruxible python --help` shows
  `cruxible python -c ...`, `cruxible python - <<'PY'` and the world stub, and
  `cruxible orient` names `cruxible python` when the folder holds
  `.cruxible/world.pyi`.

- **Compact `ClaimsDiagnostic` findings with `incomplete_reasons`:** diagnostic
  findings omit unset fields on the wire and include `incomplete_reasons` when
  completeness evaluation is partial.
- **Provider review shows what is installed:** a proposal that adds, revises
  or retires a Provider build now reviews (CLI `proposal review` and
  `approve`, MCP, SDK) its package, build key, control domain, declared
  CaptureContracts and, per operation, effect, serves, Contracts,
  `may_truncate`, entrypoint and declared endpoints, instead of "created".
  The disposable review projection moves to format 7 and rebuilds.
- **Plugin skills teach the 0.6.0 surfaces.** The governance reference sorts
  changes into cold (trust boundaries, always reviewed), warm (one observation
  settle grant, a pure `provider publish --move`, `line enable --runbook`) and
  hot (judgments pinned with `--based-on kind/id#field`, reading
  `procedure_output` Captures); the skills drop the hand-made reviewer key
  directory and cover `@derive` providers, span `expires` and the provider
  review summary.

### Fixed

- **Cached world stubs invalidate on renderer upgrades:** the world stub cache
  (`state.json`, bumped to `cruxible-world-stub-cache-v2`) records a renderer
  key hashing the client version and `world_stub.py` source (falling back to
  version alone when source is unavailable), re-rendering old v1 or upgraded
  caches automatically instead of serving stale type stubs.
- **A statement-style World `.set()` no longer drops its Claim:** `Draft` and
  `Edit` `.set()`, `.add()` and `.retire()` record the change on the draft or
  edit itself and return it for chaining, so `d.set(...)` without reassigning
  `d` keeps every Claim (it used to return a new draft and silently drop the
  change while `cruxible python --check` and dry runs passed).
- **A missing `file:` anchor says so:** an anchor that occurs nowhere in the
  cited file refuses `cruxible.doc.anchor_not_found` (it used to report
  `cruxible.doc.anchor_not_unique`); one that occurs more than once still
  refuses `anchor_not_unique`.
- **A quoted code line keeps its indentation:** a `file:` anchor's leading
  spaces and tabs are part of what it matches, so equal lines at different
  nesting depths no longer collide as duplicates, and an indented anchor no
  longer refuses `working selection anchor must be nonblank and normalized`.
  A trailing line break (LF or CRLF) is dropped; a blank anchor still refuses.
- **`existing_claim_dispositions_incomplete` names the slot:** the refusal
  says which Subject, field (and qualifier) collided and which Claim IDs went
  undispositioned; the repair adds `subject`, `predicate` and `qualifier`.
- **`cruxible query NAME` runs a named query with no parameters:** a bare
  positional that is no Subject kind but names an accepted QueryDefinition runs
  it (exit 0, an empty answer included) instead of refusing
  `cruxible.query.unknown_kind` and exiting 1.
- **`proposal review` shows every value's role,** the common `normative` role
  included, so a reviewer sees the role being approved.
- **Approve hints never name the author:** a write stopped for independent
  approval (or kept with `accept: never`) names its one eligible approver, or
  else `--signer-id '<INDEPENDENT_REVIEWER>'` (MCP `signer_id`, SDK
  `cx.signer(...)`), never the author or the caller's own signer; `init`'s
  base kit and a compiler upgrade awaiting independent approval say the same.
- **`--commit --yes` composes:** on every command with `--dry-run|--commit`
  (`principal add` among them), `--yes` beside `--commit` is a no-op instead of
  a usage error; `--yes` with `--dry-run` still refuses.
- **An observation grant may create a composite key's ends:** `scope:
  "observations"` now reads the pair ends a Subject spec creates (an
  occurrence's `inventory` and `component` with `create: if_absent`, nested to
  any depth) when the enclosing spec creates too, so `subject_creation` may
  name them; an end under a spec that does not create is still refused. The
  Runbook preview counts creations by the same rule.
- **Coverage scans no longer truncate on citation-dense workspaces.** The
  working-occurrence scan searches each source once for all cited passages
  (a shared multi-needle pass) and charges the scan budget the source's length
  once, not once per citation, so a 2 MB document holding 200 citations scans
  in about 2 MB of budget instead of 400 MB; unchanged files are answered from a
  per-process memo without a rescan. `next` no longer reports every citation of
  a large document `citation_source_unobserved` with `coverage_partial`. The
  per-source cap on coverage cards, scan proofs and citation windows in a
  `next` observation rises from 256 to 4096, so an instance with more than 256
  cited passages, or a document with more than 256 citations, keeps its
  evidence.
- **Write planning costs its changes.** Planning and lowering a write batch
  no longer carry O(batch²) terms (the identity overlay, planned-change sets,
  create-label scans and creation lookups are kept incrementally): a 400-change
  batch plans in 7,514 SQL statements instead of 39,198. Slot reads for named
  Subjects keep the lifecycle term off the index (`+lifecycle`) and seek the
  Subject-and-predicate index instead of walking every live Claim.
- **Capture conversion failures say why:** a provider capture field that
  fails Capture conversion journals the field, the error type and a bounded
  detail (never input values), and the run's terminal message carries it,
  instead of only "Capture conversion failed".

## [0.5.1] - 2026-11-22

### Added

- **`cruxible python`** runs an SDK script (`SCRIPT`, `-c CODE` or `-`) with the
  CLI's own interpreter, its resolved daemon, instance, principal and
  `--env-file` settings passed in the environment, from any repository and with
  nothing installed into that project. `cruxible python --check` type-checks the
  script with pyright against the instance's world stub (`from world import
  World`), cached per instance under `~/.cruxible/stubs/` and re-rendered only
  when the vocabulary moves; without pyright it refuses with
  `cruxible.python.pyright_unavailable`.
- **Recency queries and `since --limit`:** `query` now accepts `last_changed`
  (the generation a Subject or any of its Claims last changed) in `--order-by`,
  `--where`, and `--select` (CLI, MCP, and Python SDK), computed from maintained
  indexes rather than walking history. `cruxible since` and `cruxible_since`
  accept `--limit` / `limit`.
- **Cited passages in `get --detail evidence`:** each Capture row of `get CLM
  --detail evidence` now carries the cited passage (`passage`,
  `passage_truncated`) using the same slicing as proposal review, and prints it
  under the capture line in text output.
- **SDK convenience exports and temporal values:** write-evidence classes are
  re-exported from top-level `cruxible_client`, and date/datetime fields accept
  Python `datetime.date` and `datetime.datetime` values directly.

### Fixed

- **Same-series read-only compatibility:** a client and daemon in the same
  `major.minor` release series whose authoring contract snapshots differ (from
  0.5.1 on, e.g. a 0.5.1 client and a 0.5.0 or 0.5.2 daemon) no longer refuse
  reads: orient, query, get, since, next, whoami and the other reads serve,
  while every write refuses with `cruxible.sdk.daemon_version_incompatible`
  before it is sent. Another release series still refuses every call;
  `CRUXIBLE_SKIP_VERSION_CHECK=1` still bypasses the check.
- **MCP server and agent plugin polish:** Codex and MCP clients resolve
  workspace roots via `CRUXIBLE_MCP_WORKSPACE_ROOT` and MCP client `roots`
  (refusing plugin package/cache directories), `cruxible_init` reports
  `workspace_root` and handles already-initialized folders cleanly,
  `cruxible_console` ensures the daemon is ready, the bundled plugin carries its
  icon and refreshed docs, and `next` withholds unapproved `accept=never`
  proposals from self-activation only while another active ordinary principal
  can review them (a sole principal still sees its own held proposal).
- **Actionable `next`, `inbox`, and `review` output:** `citation_drifted` rows
  name the citing Subject and field and offer writing a new value with new
  evidence alongside rebinding; `claim_dependency_stale` rows print each
  unobserved end or changed input Claim in text output and offer a working
  `retire` repair with `get` alternatives; `inbox list` titles payloads by
  their fields rather than truncated JSON; `proposal review` separates a first
  file citation's `CaptureContract` from judged definitions.
- **Evidence resolution and freshness:** `set --evidence-contract` resolves the
  newest reading of the cited source via bounded index seeks instead of
  scanning older Captures, and `evidence_expiring` uses one clamped lead
  computation for both derived facts and served rows.
- **Cold-run ergonomics:** `orient` lists admitted evidence families (including
  `workspace_file`) beside named contracts, `cx.file(...)` in a workspace with
  no file catalog names `cx.files.add(...)` as the repair, and cold-run
  refusals and `init` docs were tightened.

## [0.5.0] - 2026-11-18

This release replaces the 0.3 configuration graph with a new state model.
Values are Claims about Subjects under ClaimTypes; every change is a proposal
checked deterministically, accepted under an approval policy with signed
approvals, and recorded in a Git ledger. Procedures and Lines automate work
over that state. One daemon owns accepted state; the CLI, the MCP server and
the Python SDK are its clients. The [docs](docs/index.md) start at the
quickstart and concepts pages.

### Breaking changes and upgrading

- **0.3 instances and configurations do not carry over.** Nothing converts a
  0.3 config-authority instance (`instance.json`, `state.db`, `config.yaml`)
  into this release's state, and this release's daemon does not open one. The
  CLI, SDK and MCP server refuse a folder whose `.cruxible/` holds a 0.3
  instance until you move that directory aside. To upgrade,
  install this release, run `cruxible init` in the project, and re-import what
  you need as Subjects, Claims and Documents (a kit can supply the
  vocabulary). See [Upgrading](docs/upgrading.md).
- **Instances made by unpublished development builds are refused, not
  converted.** An instance whose genesis seeds or compiler this release does
  not know answers `cruxible.instance.reseed_required`, and `cruxible host
  show` reports it `reseed_required`. Move it aside and re-import its content
  into a fresh instance.
- **The 0.3 surface is gone.** Entity types, relationships, workflows,
  feedback (`accept`, `approve`, `flag`), groups and `group_override`, outcome
  records and profiles, config kits, and their CLI commands, MCP tools,
  HTTP routes and client methods are removed with no aliases. Some names are
  reused with a new meaning (`cruxible init`, `kit`, `instance`, `query`,
  `procedure`, `.cruxible/`); review 0.3 scripts against
  [Same name, new meaning](docs/upgrading.md#same-name-new-meaning).
- **One public name.** The CLI is one flat `cruxible` group, MCP tools are
  `cruxible_*`, HTTP routes are `/api/v1/{instance_id}/...`, the SDK entry is
  `Cruxible` (`cx = Cruxible.connect()`; `CruxibleClient` stays the low-level
  client), refusal codes are `cruxible.<family>.<name>`, and the workspace
  directory is `.cruxible/`. Stored format tags keep their `playbill-*-vN`
  spelling, because digests and signatures cover them.
- **The MCP server is in the base install.** `mcp` is a base dependency, so
  `uvx cruxible mcp` works on a plain install; the `mcp` extra is gone
  (`cruxible[mcp]` still installs, with an installer warning). `cruxible mcp`
  is the same server as `cruxible-mcp`.
- **Supported platforms are Linux x86-64 and macOS on Apple silicon.** On
  Windows use WSL2; the `cruxible` and `cruxible-mcp` launchers refuse native
  Windows. Python 3.11 or later is required.
- **A fresh ledger is SHA-1 unless the workspace says otherwise.** An attached
  Git workspace's object format wins; `cruxible init --object-format` chooses
  explicitly and refuses `cruxible.init.object_format_conflict` when it
  contradicts the workspace.

### State, reads and writes

- **A daemon owns accepted state.** `cruxible server start` serves the HTTP
  API over a Unix socket or TCP from one state root (`~/.cruxible`, or
  `CRUXIBLE_STATE_ROOT`). The CLI finds it at the state root's default socket
  and starts a local daemon when a command needs one (`--no-autostart` to
  refuse instead). A second daemon over the same state root refuses
  `cruxible.server.state_root_locked`.
- **`cruxible init` sets up a project in one command.** It creates a host,
  writes a signed genesis with the owner principal, generates the owner's
  Ed25519 key outside the workspace, attaches the folder (Git or not) and
  installs the base kit. Rerunning it is safe; `--workspace` acts on another
  folder; `--require-independent-approval` adds a second principal's approval
  to every governed change.
- **Reads are `orient`, `query` and `get`, on every surface.** `orient` maps
  accepted state, one `--kind`, or one `--section` (documents, procedures,
  claim types, Subject kinds, queries, contracts, capabilities, runs, lines,
  runbooks, captures, principals, policies, generations, graph, pins,
  `activity` for what just happened, `sources` for when each logical source
  last landed, and more). `query` filters, follows relations and runs named
  QueryDefinitions, with `--status`, `--claims` and full replay receipts.
  `get REF` reads one thing at a chosen `--detail` (evidence, why, history,
  incoming, pairs, runs, backlinks, proof, body). Every read takes `--at` a
  generation. `get` accepts a built-in's printed `cruxible.` spelling
  (`CaptureContract:cruxible.coordinator-self-source-v1`).
- **A query filter shifts `now` by a fixed offset.** `opened_at < now - 3d`
  and `due_at < now + 12h` compare a `datetime` field with the evaluation time
  moved by a duration in `d`, `h`, `m` or `s` (fixed length, UTC). Calendar
  units refuse `cruxible.query.time_offset_unit_unsupported`; `now - 72h` and
  `now - 3d` are one definition. A saved query that shifts `now` is stored as
  `cruxible-query-definition-v4`; every other definition keeps its bytes.
- **The write verbs change values directly.** `cruxible set`, `add`, `retire`
  and `write` (a file of create, set, add, retire and document edits) lower
  into an ordinary change set and accept it when the approval policy and your
  tier allow; `--no-accept` only proposes. Each takes `--because`, evidence
  options, `--expect`/`--expect-absent` compare-and-set, and `--dry-run`.
  `@kind/id` names a Subject anywhere a Subject is taken. A `create` change's
  `key` takes `{field: value}` (CLI write files, MCP `cruxible_write`, the
  SDK) beside the full `[{predicate, value}]` form.
- **A write catalogues the workspace files it cites.** A file or section
  citation by path (in `write`, or `set`/`add` with file evidence) of a file
  `.cruxible/files.yaml` does not name catalogues it once the write is
  admitted, and the outcome lists it (`catalogued`). The catalog's derived
  name is a stable handle mapped to the file's current path; `files add NAME
  PATH` chooses one (NAME is now optional). A derived name already bound to
  another file refuses `cruxible.doc.catalog_name_exists`.
- **Cruxible names every new Subject.** A SubjectKind declares how a kind's
  Subjects are named: by key ClaimTypes (`unique` or `hint`), or minted
  (`sub-<32 hex>`). A creation names the kind and key; Cruxible assigns the id.
  A new Subject of an undeclared kind refuses
  `cruxible.subject.kind_undeclared`, and creating by a key several Subjects
  hold refuses `key_ambiguous`. Pair Subjects whose key parts are other
  Subjects have their own reads (`get --detail pairs`).
- **`set` accepts key values.** A `key<K>` field takes a canonical key, as
  authoring does.
- **A revision may not move a Claim's subject or predicate.** `revises=`
  refuses `cruxible.claim.revision_subject_moved` and
  `cruxible.claim.revision_predicate_moved`; retire the Claim and author a new
  one about the Subject you mean.
- **`next` is the repair queue.** Each row names its reason, its severity
  (`blocking`, `repair`, `warning`, or `setup` for a choice the operator owns,
  such as `line_not_enabled`), the command that repairs it, and `since` when
  its condition began. `--delta` returns only rows new since a prior result.
  `orient` counts problems and setup rows apart (`Attention: next=N setup=M`).
- **More reads for agents.** `cruxible since GENERATION` pages accepted
  change sets; `cruxible audit` ranks Claim verification work; `cruxible
  backlinks REF` lists the notes, Documents and cited sections pointing into a
  Subject; and `cruxible whoami` explains the active writer identity.
- **The floor is a greppable copy of accepted state.** The daemon writes
  `.cruxible/floor/current/<kind>/<id>.yaml` (each field's value with its
  `CLM-` and `CAP-` handles) and Documents as readable files after every
  accepted change. Grep it to find things, then `get` the ref for live
  verdicts. `workspace attach --no-floor-delivery` or `floor delivery off`
  opts out of daemon delivery.
- **`cruxible console` opens a read-only console in a browser.** It listens
  on loopback only and serves read routes; MCP `cruxible_console` opens it
  without handing the sign-in link to the agent.

### Evidence, documents and vocabulary

- **Claims cite Captures.** A Capture is retained evidence under a
  CaptureContract: a file passage (`--evidence-file PATH#ANCHOR`), a source a
  Procedure read, or your own words. A note citation stores one Capture, and
  the CLI labels it "own words in FILE". `cruxible capture read` and `get
  CAP-...` read one; `cruxible capture erase` destroys a body and keeps the
  record. `cruxible rebind` re-cites a drifted Claim on the text it rests on
  now.
- **Evidence never comes from a projection block.** A citation whose span
  touches a stamped block refuses `cruxible.projection.evidence_from_projection`
  at lowering and at proposal evaluation.
- **Documents and notes live beside the facts.** `cruxible files add/remove`
  edit the workspace catalog `.cruxible/files.yaml`; `files compile`, `check`
  and `propose` turn catalogued files into governed Documents. `write` edits
  sections and cites them in one call; `cruxible note` appends a section
  linked about Subjects. Projection blocks (`block repin`, `sync`, `detach`,
  `depublish`) hold page prose to accepted Claims; `block sync` reports drift
  and never rewrites prose.
- **`cruxible link` links existing text.** `link FILE#Heading/Path --about
  kind/id --because WHY` links a section that already exists about Subjects, as
  a note (`backlinks` lists it, and `get NOTE-...` reads it); `link FILE
  --guides ClaimType:NAME` (or `Procedure:NAME`) links a whole registered page
  to a definition as its review guidance, recorded in `.cruxible/files.yaml`
  and carried into the Document's next revision. `--unlink` removes either.
  SDK `cx.link(...)`; MCP `cruxible_link` (full profile). A page that is not in
  the file catalog refuses `--guides` with `cruxible files add` as the repair.
- **Evidence rules are for shaped payloads; workspace citations need none.**
  Every field that is not `captured` admits its author's own words and
  workspace file and section citations by default. A field's `evidence:
  [CONTRACT, ...]` (ClaimType input, vocabulary file, SDK `field(...,
  evidence=)`) names the shaped CaptureContracts it admits, and `captured`
  means such a payload is required: a file or section quote alone refuses
  `cruxible.write.evidence_required`. A rule that names one workspace file's
  contract or only a contract family can no longer be authored
  (`cruxible.claim_type.per_file_evidence_rule`,
  `cruxible.claim_type.family_rule_not_authored`; `kit build` refuses
  `cruxible.kit.per_file_evidence_rule`), and `anticipated_source_ids` and the
  SDK's `sources=` are retired. Accepted ClaimTypes that hold such rules keep
  them.
- **The vocabulary file states kinds and fields as YAML.** `cruxible vocabulary
  export|plan|apply` (SDK `cx.vocabulary.export()/.plan()/.apply()`, MCP
  `cruxible_vocabulary_export|plan|apply` in the full profile) works on
  `.cruxible/vocabulary.yaml`. Shorthands are `enum` (a list or
  `{member: meaning}`), `link`, `many`, `key` and `retired`; an enum member
  written `{becomes: other}` moves its live Claims, and `{retire: reason}`
  retires them. The YAML is strict, and a kind or field left out is
  untouched. `next` reports `vocabulary_file_behind` and
  `vocabulary_file_baseline_invalid` and `orient` shows the file's status;
  `vocabulary export` repairs both, and refuses to replace a file holding
  changes not yet accepted unless `--force`. Export writes a ClaimType with an
  `inverse` faithfully, and a refusal names every definition it cannot write.
  When `apply` is refused because a definition changed since the export, it
  lists the changed definitions (`moved`) and the repair.
- **ClaimTypes evolve through governed change.** `claim-type propose`,
  `claim-type migrate` (a successor plus every dependent Claim's
  disposition) and `claim-type retire` (CLI; SDK
  `ChangeSetDraft.retire_claim_type`) retire fields with their live Claims
  as one change set. A Claim can be retired as `superseded` beside
  `was-wrong` and `was-rescinded`. Prose belongs in Documents: a ClaimType
  cannot hold exact content (`cruxible.claim.exact_content_retired`).
- **Attestations and predictions.** `cruxible claim attest` signs that a
  principal examined the current exact Claim; ClaimTypes may require
  attestation thresholds, which `next` tracks. `cruxible prediction
  propose|settle|list` tests a Claim against a later accepted observation.

### Governance and review

- **Every change is a proposal under an approval policy.** The policy is a
  governed singleton in the genesis tree: one ordinary principal suffices by
  default, and `--require-independent-approval` requires a second principal,
  never the creator (`cruxible.approval.creator_forbidden`). Tightening is an
  ordinary change; loosening must satisfy the current policy.
- **Proposal verbs cover the whole lifecycle.** `cruxible proposal list`,
  `review` (with each item's own reason), `approve` (signs with your key;
  the completing approval activates), `activate`, `reject`, `readmit` (a
  stale proposal, by its author) and `withdraw` (an open proposal that will
  never activate). A change set's `rationale` becomes the candidate commit's
  subject.
- **`proposal review` reads like the write that made it.** Each value change
  prints as a write outcome, with its role and the Captures it cites and their
  text (an erased body says who erased it, when and why; a missing one says
  `unavailable`); each definition gets a typed block (a Line's bindings and
  parameters, a mandate's ClaimType table, a Runbook's steps, a Trigger's
  schedule). `--changes-from` and `--definitions-from` page them; grouped
  rows moved to `--json` (MCP: `groups=true`). The same text is `str()` of
  the SDK summary and the `proposal approve` prompt. A withheld summary also
  leaves out definition fields.
- **A second agent reviews.** A `--no-accept` proposal under a policy that
  needs no approval waits as `ready_to_activate` and `next` lists it; the
  agent guidance says a different agent reviews it and approves or activates.
- **Review is Git.** Candidate commits carry a readable summary, and the
  daemon's evaluation and signed approvals ride as notes
  (`refs/notes/cruxible-eval`, `refs/notes/cruxible-approval`). `cruxible
  ledger set-mirror URL` (or `init --mirror-url`) publishes the ledger to a
  remote after every write; `ledger publish` waits for it. The URL never
  carries a credential: the daemon reads `CRUXIBLE_MIRROR_TOKEN`.
- **Principals sign; credentials authenticate.** `cruxible principal
  add|rotate|revoke|recover` govern principals (`--kind ordinary|recovery`);
  `cruxible credential mint|rotate|revoke|claim-bootstrap|recover-admin`
  manage bearer credentials over four tiers (`read_only`, `governed_write`,
  `graph_write`, `admin`). `--capability-ceiling` caps a daemon; a
  `read_only` daemon refuses every run and dispatch.
- **Compiler upgrades are governed and one-way.** `cruxible compiler upgrade`
  previews, then proposes, signs and activates when nothing else is needed.
  This release installs one compiler and no upgrade path, so it answers
  `already_current`; back up before any future upgrade (see
  [Upgrading](docs/upgrading.md#back-up-first)).
- **An approval bound to the reviewed candidate signs that candidate or
  nothing.** When accepted state moved and the proposal was proposed again at
  the head, an approval that names the reviewed candidate digest (CLI
  `proposal approve --candidate-digest`, new; MCP `candidate_digest`; the SDK's
  `approve(reviewed=...)`) refuses
  `cruxible.approval.reviewed_candidate_changed`, naming the new proposal and
  whether its members are identical. MCP used to sign the new candidate, and
  the SDK returned it unsigned. With no digest, the CLI and MCP sign the new
  candidate when its members are identical, as before, and refuse the same
  way when a landing for a late-registered signer changed them. The HTTP approval
  challenge and approval requests take an optional
  `reviewed_candidate_digest`; against a daemon too old to accept it, a bound
  approval refuses `cruxible.approval.reviewed_binding_unsupported` and signs
  nothing (it is never sent unbound instead).
- **A proposal proposed again at the head closes as `superseded`, not
  `withdrawn`.** `get` and `proposal list` show `superseded_by` and
  `closed_by`, the principal whose approval, activation or readmit closed it;
  it used to read as withdrawn by its author. `proposal approve` prints the
  proposal beside the candidate it signed.
- **`orient` says its `next=` count leaves out workspace rows.** The count is
  accepted state only (`attention.next_scope: accepted_state`; the text line
  ends `(workspace rows not counted: next)`), so `next=0` is no longer read as
  an empty queue while `next` lists Claims whose cited files changed.
- **A review shows the guidance of every guided field it touches.** A large
  change set asked guidance for the first 20 ClaimTypes it met in member order,
  so a guidance line could be missing, and differ between two submissions of
  the same change. The cap now counts guided definitions, in name order.
- **Two pending writes that cite the same new file no longer conflict.** Each
  carries the file's CaptureContract; when the first landed, the second went
  `awaiting_readmit` on that identical contract and left the open list. A path
  the head holds exactly as a proposal proposes it is no longer stale.

### Automation: Procedures, Lines and capabilities

- **Procedures, Lines, Triggers, Mandates and Runbooks.** A Procedure is a
  fixed graph of steps: read accepted state, read a source through a slot,
  extract records, and end in a `claims` terminal, an inbox post or a
  proposal. A Line runs one with inputs, budgets and an authority ceiling
  (`observe`, `propose`, `settle`); Triggers fire it (cron, cadence, Capture
  landing, window close, generation accepted); a Mandate grants propose or
  settle within a scope. `cruxible line enable|disable|run|evaluate|dispatch`
  operates Lines, `cruxible runbook preview|run` runs an ordered list of
  them, and `cruxible inbox` judges findings a Line could not decide.
  Procedures never read the clock: time enters only through Triggers.
- **`next` shows the instants a scheduled Trigger missed.** A cron or cadence
  Trigger fires only while the daemon runs, and an instant that fell due while
  it was down is not fired late. After a restart `next` lists one
  `trigger_instants_missed` row per such Trigger (first and last missed
  instant, count, target) with the repair for its target: `cruxible runbook
  run NAME`, `cruxible action run NAME`, or a Line evaluation over the range.
  The row stands until the target has run.
- **Claims are declared as templates.** A `claims` terminal declares the
  Subject key and the ClaimTypes it may write; the Line's Mandate decides
  whether the change is proposed or settled. Records an extract cannot read
  are refused alone (`extract_refused`), and their siblings still write.
- **Measurements resolve from real evidence.** `cruxible procedure measure`,
  `readings` and `dispose` evaluate a Procedure's declared measurements inside
  their window and credit the grain a run reached.
- **Capabilities name what a slot needs.** A Capability is a versioned
  artifact (`cruxible-capability-v1`: name, version, description, effect, in
  Contract, out Contract). A Procedure slot names one, never a provider
  binding: `slots: {read: {capability: workspace.file@1}}`, with optional
  `may_truncate`. `orient --section capabilities` and `get
  Capability:NAME@N` read them.
- **A Line binds each slot by capability and fit.** A provider operation
  declares the capability names it `serves`; a Line binds each slot to an
  operation that serves its capability and whose request and result fit
  structurally (and whose CaptureKind layouts cover the slot's). Refusals:
  `cruxible.line.slot_unfilled`, `cruxible.line.slot_ambiguous`,
  `cruxible.line.binding_unfit` (declares it but does not fit, naming the
  first failing path), `cruxible.line.binding_undeclared` and
  `cruxible.line.binding_builtin_mismatch`. Each binding refusal, with
  `binding_unavailable`, ends with its repair.
- **`authoring example` prints templates that compile.** The Procedure example
  calls a `workspace.file@1` slot and extracts over its CaptureKind's layout.
- **`runbook preview` names builds and capabilities.** A provider build prints
  as `Provider:NAME/<12 hex>`, and each call ends `(capability NAME@N)`.
- **CaptureKind layouts and a thin EXTRACT step.** A CaptureContract may
  declare a `layout` over a json or csv decoding: header fields and named
  record sets (`at`, `key`, `row: name@N`, `fields`, `count_at`). A successor
  may only add header fields, record sets and optional row fields. The
  EXTRACT step names a set, `{capture, records: <set>, header: [names]}`,
  plus `duplicates`, `only_keys` and a key-type override; acceptance pins the
  row Contract. Full extract specs inside Procedures are gone. SDK:
  `Sequence.extract(name, capture=..., records="set", header=...)`.
- **Every Capture a call returns is a named field of its result.** Each is a
  `capture<K>` field of the result Contract; a result Contract that is itself
  the Capture wire refuses `cruxible.provider.result_is_capture`.
- **Reading workspace files is two builtin capabilities.** `workspace.file@1`
  takes `{logical_source, relative_path}` (optional `workspace`, `revision`);
  `workspace.files@1` takes `{logical_source, glob, max_files?}` and returns a
  sorted list of Captures. Only Cruxible's builtin (`cruxible-builtin`) serves
  them; a provider package declaring a `workspace.` capability refuses
  `cruxible.provider.capability_reserved`.

### Kits and providers

- **Kits distribute definitions as governed change sets.** `cruxible kit
  build` exports owned definitions (ClaimTypes, SubjectKinds, Contracts,
  capabilities, CaptureContracts, queries, Procedures and Documents), the
  provider packages they need, and an automation template adopters tailor, as
  one self-contained release. Authority, Lines and state are never kit
  content. `kit add` takes
  `base`, a kit directory, an OCI image layout or a registry reference
  (bare names resolve under `ghcr.io/cruxible-ai/kits`), diffs it against the
  instance and proposes the difference as one change set. `kit pull` fetches
  and verifies without installing; `kit status` lists installed kits, local
  edits and newer releases; `kit remove` retires what a kit owns.
- **`kit build --file PATH` carries plain files.** A README or reference page
  (repeatable) is copied into the built kit at its workspace-relative path and
  listed in the manifest's `files` with its sha256. Such files are for the
  reader: they are never installed and stay outside the content digest. A
  missing file or a path outside the workspace refuses
  `cruxible.kit.file_refused`. MCP `cruxible_kit_build` takes `files`.
- **The base kit ships inside Cruxible.** Kit `base` 1.0.0 owns the `web.` and
  `workspace.` names and holds 8 capabilities (`web.fetch`,
  `web.fetch.pages`, `web.render`, `web.render.dom`, `web.search`,
  `web.search.results`, `workspace.file`, `workspace.files`), their request
  and result Contracts, and the CaptureKind `web.search-results` with a
  layout. `cruxible init` installs it as the instance's first change (`Base
  kit: base 1.0.0 installed`); under `--require-independent-approval` it stops
  at a proposal a second principal approves. `kit status` lists it (`source:
  bundled`); `cruxible kit add base` installs or upgrades it offline.
- **No web provider is installed at init.** Run `cruxible provider install
  cruxible-provider-web` to add one.
- **A kit can require a kit.** The manifest's `requires: [{kit_id,
  min_version}]` is written by `kit build` when the kit pins another installed
  kit's definitions, which are left out of the bundle. `kit add` refuses
  `cruxible.kit.requires_missing` (repair: `cruxible kit add base`) and
  `cruxible.kit.requires_unresolved`; `kit remove` refuses
  `cruxible.kit.remove_required` while another kit requires it. `kit status`
  and the `kit add` preview show `requires base >= 1.0.0: met`.
- **`kit status` says what is installed.** It labels the digest `content
  sha256:`, says when installed content differs from the available release of
  the same version, and shows a pending base kit add with the command that
  approves it. `kit remove base` refuses `cruxible.kit.base_required`: the
  bundled base kit cannot be removed.
- **Provider registration schema 3.** Each operation declares `description`,
  `source` (`path`, optional `repository`, `revision`), `serves` (capability
  names without versions, at most 16), its own `in` and `out` Contracts,
  `effect`, optional `may_truncate`, refusals and entrypoint. The package
  carries copies of every Contract and CaptureKind its operations reach in
  `declares`, plus `built_against` as a record. A provider installs without
  any kit present. Schema 2 packages are refused; rebuild them against
  schema 3.
- **Providers install by name.** `cruxible provider install NAME[==VERSION]`
  (or a local wheel) proposes the registration; `provider list`, `move`
  (re-pin Lines to another build) and `retire` manage builds.

### SDK, MCP and plugin

- **The SDK reads as typed Python.** `cx.world()` returns the accepted
  vocabulary as objects (`w.sec.package`, enum members as values),
  `World.describe()` lists verbs, kinds and fields, and `cruxible stub
  [--out]` writes a `.pyi` so a misspelled kind or field is a type error.
  `ChangeSetDraft.subject(...)` and `.claim_type(...)` return references
  usable elsewhere in the same set.
- **SDK first use is shorter.** `print()` of `cx.orient()`, write outcomes,
  query pages and vocabulary results shows the text the CLI prints.
  `ChangeSetDraft.field(...)` and `cx.claim_type(...)` take a short form
  with defaults; `cx.files.add/remove` edit `.cruxible/files.yaml`;
  `cx.next()` takes the CLI's default window; `accept=` takes a bool. World
  drafts accepted in one write are references in the next, and a key
  starting with a digit gets an `x`-prefixed id and the write says why.
  `Cruxible.connect(workspace=...)` refuses a folder that does not exist.
- **MCP has a default and a full profile.** `CRUXIBLE_MCP_PROFILE` selects
  `default` (reads, writes and everyday work) or `full`; `CRUXIBLE_MODE` caps
  the tier. `cruxible_init` sets up a bare folder. `cruxible mcp` logs
  warnings and errors only; `FASTMCP_LOG_LEVEL` or `CRUXIBLE_DEBUG` turn
  request logs on.
- **SDK write batches create Subjects.** `batch.create(kind, key=...)` returns
  a handle usable as `subject=` or a value in the same write, and a
  `cx.new_subject(...)` draft works in the same places.
- **A plugin for Claude Code and Codex.** `plugins/cruxible` ships five
  general skills (`survey`, `adopt-kit`, `create-state`, `automate-state`,
  `review-state`) and a lean MCP catalog; see `plugins/README.md`.

### Operations

- **Daemon lifecycle verbs.** `cruxible server start|stop|restart|status` and
  `server install-service` (a user service). `server stop` reports what it
  observed and exits non-zero with `cruxible.server.stop_not_confirmed` when
  the state root was not released. A restart logs each startup step and
  `server status` says which one is running.
- **Instance lifecycle.** `cruxible instance decommission` ends one
  instance's governed writes without deleting a byte; reads keep serving.
  `cruxible instance rebuild-next` rebuilds the `next` worker's state from
  nothing. `cruxible host create|show` allocates and inspects hosts.
- **Provider-lane detail.** `server status` reports a degraded Provider
  lane's reason; transient process-table failures surface their
  bounded count, retained ring occupancy, and last typed message in the
  lane's detail.
- **Client timeouts.** `CRUXIBLE_CLIENT_TIMEOUT_S` sets the client's read
  budget; a value that is not a positive number is refused.
- **Runtime image and isolated executors.** A container image is published
  per release (see `docs/hosted-runtime-image.md`). The daemon registers the
  isolated Provider executors advertised under the `cruxible.isolated_executors`
  entry-point group, all or nothing, and `server status` lists them; Cruxible
  registers none.

### Security

- **The shared hosted profile executes no customer code.** Under
  `CRUXIBLE_HOSTED_SERVER_PROFILE=shared`, Provider execution is refused
  (`customer_code_execution_unsupported`) before any secret is resolved
  unless an isolated executor is registered; an unknown profile value refuses
  `hosted_profile_unknown`.
- **Workspace reads stay inside authorized roots.** The daemon decides on
  each path component's real on-disk name and denies Git metadata, Cruxible
  control paths, custody and key files, and the daemon state root,
  case-insensitively. Each read is journaled with a receipt of the exact bytes.
- **A decommissioned instance closes its whole write plane** (approvals,
  attestations, runs and every other governed write), and the state-root
  lock file is kept at `0600`.
- **Bearer auth is required on TCP** and off by default on a Unix socket.
  With auth off, a principal ID is a claim of identity, not authentication;
  see `SECURITY.md` for the trust boundary and reporting.
- **Releases carry PyPI attestations and per-wheel CycloneDX SBOMs**, and
  dependency floors (`mcp`, `certifi`, `uv`, PyJWT) are raised past known
  advisories.

### Fixed during the release candidate

- **A closed proposal says who closed it, when and why.** `get PROPOSAL`
  printed `reason: rejected` and none of the reviewer's `proposal reject
  --reason` text, so an author could not read why. The card (CLI, SDK
  `cx.get`, MCP `cruxible_get`) and each `proposal list` entry now carry
  `closed_by`, `closed_at` and `closed_reason` for a rejected or withdrawn
  proposal; `proposal list` prints them under the row (the reason cut at 200
  characters), and `get` prints the reason whole.
- **`get` takes a proposal id without `sha256:`.** The bare hex id, whole or
  a prefix of at least 8 characters (also after `Proposal:`), answered
  `cruxible.get.ref_not_found`; it now names the proposal when no artifact has
  that name.
- **A proposal proposed again at the head reviews the verdicts it lands
  with.** A pending write that an earlier-written sibling overtook was judged,
  when approval proposed it again at the head, at the sibling's time, before
  its own evidence existed: `proposal review` (CLI, SDK, MCP) showed every
  value `verdict uncovered`, then it landed `supported`. It is now judged no
  earlier than its source.
- **An explicit none reaches the daemon.** `cruxible set --none`, MCP
  `cruxible_set`, SDK `cx.set` and write files sending a none on a one-valued
  field failed request validation (`body.value.NoneValue.none: Field
  required`) before any check. The none now arrives; a field with no declared
  inverse refuses it with `cruxible.write.inverse_undeclared`.
- **A refused preflight reads refused.** A one-shot `authoring submit` whose
  payload failed preflight answered `proposed` with no proposal and exited 0.
  It now answers `refused` (reason `preflight_refused`, SDK
  `AuthoringRefused`), exits 1, and names a revised payload as the next step.
- **Intent commands refuse caller faults by code.** An unknown, malformed or
  other actor's intent ID, or a revision of a submitted intent or of another
  kind, answered 500. They now refuse `cruxible.authoring.intent_not_found`,
  `intent_other_actor`, `intent_submitted` or `intent_kind_changed`, each with
  a repair.
- **`block repin` renders a still-rendered block again.** The repair `next`
  and `block sync --check` name for a stale rendered block kept the old table
  and stamped it current. Repin now renders a block whose body is still its
  query's rendering (other backings kept), and refuses, writing nothing, when
  it cannot prove or render it. `block repin` and MCP `cruxible_block_repin`
  take the page's workspace path or its catalog name; MCP block repairs use
  the tools' own argument names; `block detach` with nothing to detach reads
  `unchanged`.
- **`workspace attach` attaches an uninitialized host,** as its help says:
  the registration, config and `--no-floor-delivery` choice land, and it ends
  `next: cruxible init`.
- **`kit remove` removes a kit.** It refused even on a fresh instance
  (`cruxible.query.pair_hop_invalid`). A query's traversal checks now apply
  only to a live query (compiler revision 73, `retiring-query-traversal`;
  revision 72 instances are refused for reseed), and removal keeps a pair
  kind's endpoint ClaimTypes beside Contracts, capabilities and Documents. A
  removal blocked by dependents now counts them by kind with a repair instead
  of printing every one, records nothing, and exits 1; so does a blocked
  `kit add` commit.
- **`get` reads a `.json` id as its Subject.** A `kind/id` ref ending in
  `.json` (an SBOM file name as an inventory id) resolves as the Subject when
  its kind is declared. A cut value's hint says `--json for all`, and a cut
  many-valued field adds one `cruxible get SUBJECT --json` line instead of one
  per Claim.
- **`server restart` returns.** The old Unix-socket listener was carried
  across the re-exec, so a waiting restart could hang past `--timeout`. The
  listener is no longer inherited, and each wait probe is bounded by the time
  left (at most 5 seconds).
- **`ledger publish` exits 1 when publication ends `behind`,** and prints
  Git's multi-line reason one line at a time.
- **Every attributed write needs a named principal.** A request naming no
  principal (the auth-off implicit `operator`, such as an MCP server with only
  `CRUXIBLE_MCP_KEY_DIR`) approved, activated, rejected and withdrew
  proposals, and could erase a Capture, attest a Claim, propose and settle a
  prediction, decommission an instance, rebuild `next`, install, move or
  retire providers, build, add or remove kits, propose a compiler upgrade or
  a principal change, measure and dispose, and start runs, with records naming
  `operator`. Every write whose record names who did it now refuses such a
  request with `cruxible.identity.principal_unconfigured` (repair: name a
  principal). `init`, Line enable and disable and Capture uploads are
  excepted. Readmit by anyone but the author refuses
  `cruxible.proposal.readmit_not_author`.
- **Activation waits for approvals.** Activating an unapproved proposal whose
  base moved landed it at the head; it now refuses
  `cruxible.approval.requirement_unsatisfied`, naming who may sign, and
  changes nothing. Acting again on an accepted proposal (approve, activate,
  withdraw or reject) refuses `cruxible.proposal.already_accepted`, with its
  git oid and generation, instead of calling it stale, and a repeated approval
  stores nothing.
- **A landed proposal names its source.** Approval and activation receipts
  carry `readmits`; acting on the replaced proposal refuses as superseded,
  naming the replacement. While approvals remain, the approval receipt names
  `required_signers` and `eligible_signers`, and `proposal approve` prints
  whose signatures are outstanding.
- **A reviewer registered after the proposal can approve it.** Its approval
  lands the proposal at the head first (the signer's eligibility is checked
  before anything lands), instead of refusing `principal is absent`; a change
  set holding a ClaimType lands as its author's readmit would. A caller
  without approval rights gets `cruxible.approval.signer_after_base`; the SDK
  names the landed proposal to review. A kit change or a generated ClaimType
  migration refuses `cruxible.proposal.readmit_requires_resubmission` for such
  a reviewer, naming its author and the command that remakes it, and publishes
  nothing.
- **The MCP mode cap is enforced by the daemon.** A client may send a ceiling
  with each request that can only lower its tier; the MCP server sends its
  `CRUXIBLE_MODE` cap. Activation inside writes, `kit add`, `kit remove` and
  `provider move` (proposed below `graph_write`) and a Line's later automatic
  runs respect it. `cruxible_whoami` reports `mode_cap` and
  `effective_permission_mode`; a tool above the cap refuses
  `cruxible.mcp.mode_insufficient`.
- **An unchanged Procedure run stores far less.** Item dependency records cite
  their terminal's shared set by digest, a Query read's stored result leaves
  out its evaluation instant, a claims terminal's evidence item list is a
  run-free body cited by digest, and a run-journal head move that matched
  nothing journals no Line coverage.
  A run in which no source changed stores no new document and fires no
  Trigger, and its values are counted `unchanged`. It still appends its run
  records to the instance's journal: the journal grows with every run by
  design, no command prunes it, and it is part of the instance, backed up with
  the ledger. When a source's raw response changes without changing what is
  derived from it (a vulnerability database editing an advisory's metadata,
  say), the derived document is recorded again with its new inputs and its
  Trigger runs once more; that run changes no Claim and adds no new inbox item.
- **Repairs and next lines run as written, in each client's spelling.** A
  refusal's repair printed an operation id and JSON on the CLI (`Repair:
  cruxible.proposal.readmit {"dry_run":true}`), and MCP and SDK results named
  CLI commands. One renderer now prints a `cruxible ...` command on the CLI
  (a retry repeats the caller's own command and selectors), the tool call with
  its own argument names on MCP, and the `Cruxible` call in the SDK (as a
  traceback note on a refusal); an operation a client lacks names the client
  that has it. Operands only the caller holds show as quoted placeholders
  (`'<TEXT>'`, `<SIGNER_ID>`) that refuse if sent unchanged, and a line left
  with only a content placeholder renders as a preview. Writes name their
  required `--because`; a stale retire repairs with a retire; a dry run's next
  line keeps `--no-accept`; an approval stop names its signer; `since` and
  `audit` print a runnable next page; `credential rotate` repairs with
  `rotate --key-dir`; a revoked bearer token refuses
  `cruxible.auth.credential_unrecognized`; `next` dispatches a Line by name;
  `kit add`'s missing requirement names a release or local build. The `next`
  state rebuilds once (format 16).
- **A change set landed at the head keeps its reason.** A write approved or
  activated after the head moved landed by its own bytes with no rationale, so
  `get --detail history` and the successor's review showed no `reason:` for
  it. The landed proposal now carries its source's `--because`.
- **Query cards and `now` refusals read plainly.** `get query:NAME` printed a
  cut Python repr of its definition (`from_=`, `params_contract=none`); it now
  prints each authored clause (`from`, `where` with any `now - 3d`, `fields`,
  ...) on its own line. `now` against a `date`, string or enum field refuses
  `cruxible.query.value_type_mismatch` with "now compares only with a datetime
  field", instead of `cannot compare string with timestamp` or the field's
  operator list; a field type of `timestamp` (or `integer`, `boolean`, ...)
  names the type meant (`datetime`); and a refused preflight's CLI line no
  longer repeats a refusal code or adds the blocked check that refusal caused.
- **A Runbook's schedule shows on the Lines it runs.** `orient --section
  lines` read `manual` for a Line only a Runbook's Trigger runs; it now reads
  `runbook Trigger:NAME`, and the text prints the section under a header row
  with `-` for an empty cell. A live cadence or cron Trigger's card carries
  `next_fire`, its next instant after the read.
- **SDK results print short text.** `print()` on `cx.whoami()`, `cx.kits()`,
  `cx.proposals()`, a Runbook's `preview()` and `run()`, an approval or
  activation receipt, a Line enablement and `inbox().get()` (and an inbox
  disposition) showed a one-line model dump thousands of characters long. Each
  prints what the CLI prints for it (whoami, kit status and receipts a short
  text of their own), and `repr()` is its first line. An approval receipt
  names who signed and who sent it: `approved ... by reviewer (sent by
  owner)`, then who activated.
- **`get RUN-...` prints a short card.** A finished run's text listed every
  outcome and terminal detail (120-380 KB on a security kit run). It now
  prints the nodes block, outcome counts by kind, one line per terminal and a
  cut result; `--detail proof` (and `--json`) keep everything.
- **History and review name a re-cite one way.** `get SUBJECT --detail history
  --field F` no longer prints the Subject's own `rev 1` line above the field.
  A same-value `set` on new evidence prints `reobserve ... (value unchanged)`
  in the write outcome and review (history: `reobserved`), and `rebind` is
  used only when a held citation was replaced (history: `rebound`).
- **One `write` re-cites every Claim an edited section drifted.** A `write`
  file (CLI or MCP `cruxible_write`) holding `rebind` changes refused
  `cruxible.write.file_evidence_unobserved`; the rebind's new text is now read
  on the writer's side as a `set`'s evidence is, so N drifted Claims land as
  one proposal.
- **CLI `proposal approve` with no principal refuses as every proposal act
  does** (`cruxible.identity.principal_unconfigured` or `credential_unbound`),
  adding that `--principal-id ID --key FILE` signs as that principal.
- **One lookup for the key that signs as a principal, on the CLI, the SDK and
  the MCP server.** `--key`; `CRUXIBLE_PRINCIPAL_KEY`, unless
  `CRUXIBLE_PRINCIPAL_ID` names another principal; the settings remembered for
  that principal on this instance; the folder's identity record when it names
  it; the default key directory. It is never another principal's key.
  `CRUXIBLE_PRINCIPAL_ID=reviewer cruxible proposal approve ID --yes` and
  `--signer-id reviewer` now sign wherever the reviewer's settings are
  remembered (the first found no key; the second signed with the owner's key
  and failed in `SigningKeyError`). With no key the refusal names the repair
  of the client that printed it. `next` lines that name a signer print
  `--signer-id ID` with no `--key FILE`. MCP `cruxible_proposal_approve` reads
  `CRUXIBLE_PRINCIPAL_KEY` as a principal's `cruxible.env` sets it, beside
  `CRUXIBLE_MCP_KEY_DIR`, and signs as `CRUXIBLE_PRINCIPAL_ID` by default. SDK
  `cx.signer(ID)` opens a principal's approval signer from the same lookup
  (`cx.signer()` for the connection's own principal); the SDK's `next` spells
  `approve(signer=cx.signer("reviewer"), ...)`.
- **A kit repair names the base kit, and never invents a reference.**
  `cruxible.kit.requires_missing` for the bundled base kit and a stale base
  kit proposal's `readmit_requires_resubmission` printed `cruxible kit add
  '<KIT>'`; they now print `kit add base`, recognized by the kit's id and
  content. Any other kit keeps the placeholder, because the daemon holds the
  kit's bytes and a free-form source label, not a reference it can vouch for;
  the message names the release and that label. A kit that requires a kit
  whose own add awaits approval, in a release that meets the requirement, is
  refused with that proposal's approval as the repair.
- **`link --guides` on an unregistered page names the caller's own repair**:
  `cx.files.add(...)` on the SDK, and on MCP the CLI command marked as the
  CLI's (no MCP tool edits the file catalog).
- **`kit status` stops saying `kit add proposed` once the proposal closes.**
  A kit add that stopped at its proposal (the base kit under independent
  approval, or a resumed kit add) was listed as proposed after it was accepted,
  rejected or the kit was removed; it is now listed only while its proposal is
  open or awaits readmission, on the CLI (`--offline` too), SDK and MCP alike.
  One awaiting readmission says so and names the `kit add` to re-run: `kit add
  base` only for the bundled base kit (by id and content digest), otherwise a
  placeholder with the recorded origin beside it.
- **A kit add whose provider installs await an approver says so.** Its preview
  and its `awaiting_providers` commit answered `approval_required: false`
  under `independent_approval_required`; both now answer true.
- **Removing and re-adding a kit say what happens.** The removal preview says
  the definitions it retires cannot be added back in this release (or
  `retires nothing`). A `kit add` refused for
  re-adding retired definitions prints each refusal once with a count, plus the
  repair, instead of one refusal per definition. A refused kit change prints
  no `Proposal:` line (`--json` keeps the id); one left open because accepted
  state moved after admission names it and how to withdraw it
  (`proposal_open`). The plan says `re-adds a retired definition` rather than
  `you retired`.
- **`vocabulary export` keeps what a field means in sight.** It left out
  `evidence_requirement: captured` and `permitted_roles` whenever lowering
  could derive them, and spelled reserved contracts `playbill.`; it now writes
  `captured`, every field's `permitted_roles` (a sole `[normative]` too), and
  `cruxible.` names, and export then plan on an untouched vocabulary
  still changes nothing. `proposal list` names an awaiting-readmit proposal's
  changed paths by their public kind-qualified names (`--json` keeps the
  paths).
- **One note reads one status.** `get REF --detail backlinks` (CLI, MCP
  `cruxible_get`, SDK `get`) said `[unknown]` for a note section that
  `backlinks` called `[unchanged]`; it now checks section rows against the
  workspace the same way.
- **Reviews show what a new field, guidance link or note says.** `proposal
  review` printed only `created` for them. A new ClaimType now shows its value
  type, cardinality, kinds, roles, evidence requirement and admitted contracts
  (public names); a Document its title and links (`guides ClaimType:...`); a
  note its section and the Subjects it is about. A note's section Capture now
  counts in the review's access decision, so a reader it is withheld from sees
  neither version's file or heading path. The review cache rebuilds once
  (format 6).
- **A note's handle reads with `get`.** `get NOTE-...` (or `Note:NOTE-...`),
  the handle `link` and `backlinks` print, answered `ref_not_found`; it now
  answers a note card (file, section, the Subjects it is about, the Capture of
  its bytes) on the CLI, MCP `cruxible_get` and SDK `get`, with `history` and
  `proof` too. A reader the section's Capture is withheld from sees the note,
  its Subjects and the Capture handle without the file, heading path or section
  digest, with a `withheld` notice, as `backlinks` does.
- **A lost or replaced re-observation journal no longer fails reads.** When
  the journal under `exhaust/claim-reobservations/` is behind its projection,
  or is not the one the projection was built from, the projection rebuilds
  from the journal instead of applying new records under reused sequences or
  refusing `orient`, `next`, `get` and `query` with
  `cruxible.claim.reobservation_journal_corrupt`.
- **`next` follows a new typing of a cited Capture.** A row map recorded
  after `next` stored a Claim's facts can withdraw the Claim's row evidence;
  the Claims citing that Capture are now derived again, so `next` and a direct
  read agree. The `next` state rebuilds once after the upgrade (format 20),
  so the first `next` is slower.
- **A re-observation record whose stored payload was lost no longer fails
  reads.** The record is skipped as unavailable evidence when the projection
  is rebuilt (after an upgrade, for one), and every other record is served.

## [0.3.2] - 2026-08-06

- **Procedure reads show their run-ledger track record.** List and detail
  surfaces now attach a `track_record` block, so dead procedures are visible
  before an agent chooses one. Its verdict buckets are exhaustive — `succeeded`,
  `failed`, `refused`, `budget_exceeded`, and `in_flight` for started but
  unfinalized runs always sum to `runs` — so a procedure that exhausts its
  budget on every invocation reads differently from one whose invocations are
  still running. The block also carries `last_succeeded_at` and
  `top_refusal_reason`, the most frequent refusal classification. The summary is
  computed once for a whole list page. `linked_outcomes` remains reserved as
  null.

- **Procedure runs now advance the instance read revision.** The run ledger was
  classified audit-only, which was defensible while runs were readable only
  through their own listing. Deriving `track_record` from those rows makes them
  read state, so starting a run and finalizing one each bump `read_revision`,
  refusals included. Without this a procedure page could be read at one
  revision, a run could land, and the next page's continuation token would
  still validate against an unchanged counter — a paginated read spanning two
  states with nothing to detect it, and working-set records reading fresh while
  their buckets were stale. Continuation tokens and working-set freshness now
  react to procedure invocations the same way they react to any other write.

- **Refused procedure runs record why they were refused.** A `refused` run now
  persists a `refusal_reason` classification (`procedure_not_live`,
  `definition_digest_changed`, `tier_not_permitted`, `preflight_refused`,
  `precondition_evaluation_failed`, or `precondition_unsatisfied`) alongside its
  receipt, and procedure reads report the most frequent one. Existing instances
  gain the column on first open through storage migration
  `0005_procedure_refusal_reason`; runs refused before the upgrade keep a null
  reason and are excluded from the most-frequent count rather than being lumped
  into an "unknown" bucket that would outvote every reason observed since.
- **Core boundary traffic is measurable per instance.** HTTP routes, MCP tools,
  and locally invoked CLI service verbs now add call, error, serialized-response-byte,
  and total/maximum duration counters to one aggregate SQLite row per surface,
  without storing per-call events. `cruxible telemetry summary` and
  `GET /api/v1/{instance_id}/telemetry/summary` expose the counters and their
  earliest recorded timestamp at the read-only tier. Which surface a call lands
  under follows the boundary it actually crossed: **against a governed daemon,
  an MCP call reaches core over HTTP and is counted under the HTTP route name,
  so the MCP-tool dimension exists in local (direct-instance) mode only.** A CLI
  command records its emitted bytes and wall time under a `cli:<command>` row,
  while each service verb it invoked keeps its own measured duration. Refusals
  count as that instance's errors — permission-tier, ownership, and direct-write
  denials included; the one exception is a credential scoped to a different
  instance, whose refusal is not the addressed instance's traffic and is not
  counted against it. Recording never touches storage on the request path:
  observations aggregate in memory and a background flusher writes them, never
  waiting on a busy or unavailable store, so the underlying request result and
  timing are unchanged either way. A batch the store refuses is retried on the
  next flush rather than lost, and whatever capture genuinely could not keep is
  published on the summary as `dropped_observations` / `dropped_events` so an
  undercount is visible instead of silent. `cruxible server start` is excluded
  from CLI collection — the daemon's traffic is counted at the HTTP boundary
  that serves it.

- **Procedure proposals catch impossible input contracts before they enter the
  library.** Definition-time authoring lint now blocks a step reference such as
  `$input.transactions_arguments` when `contract_in` does not declare that
  field, naming the step, reference, and the contract's typed required/optional
  fields. A contract that sets `allow_extra` (including the built-in
  `cruxible.JsonObject`) accepts undeclared references, since the payload may
  legitimately carry them. This deliberately changes `propose_procedure`
  behavior: statically-wrong definitions that were previously accepted are now
  refused. The same lint also runs at accept time, so a proposal that was left
  pending before this change can now fail on `resolve --action accept` and must
  be fixed and re-proposed. The existing produced-alias check still blocks
  invalid `returns`. The lint reads only the step fields the runtime resolver
  itself walks, so literal prose that happens to quote a reference — an
  `assert` message telling an operator to supply `$input.foo` — is text, not a
  reference, and no longer blocks a definition that runs correctly.
  Non-blocking proposal warnings flag declared-but-unused inputs, read-implying
  names backed by side-effecting providers, stringified JSON-object step
  inputs, a whole declared string field handed to an `arguments` parameter
  (an opaque bundle the contract cannot validate), a procedure bundling reads
  with side-effecting steps or declaring more than five provider steps, and
  `max_provider_calls` headroom above the expanded provider-call count.
  `get_procedure` now returns `contract_in_schema` — the resolved input field
  shape (per-field defaults, enums, descriptions, and the nested `json_schema`
  a `json` field is validated against), the contract description, the
  `allow_extra` flag, and `input_example`: a worked payload carrying every key
  the caller must supply, which `cruxible procedure show` prints in human mode
  too. Run-time contract refusals are covered by the same typed
  required/optional schema echo, and both surfaces now share one requiredness
  rule — a field carrying a default is optional to supply, because contract
  validation fills the default before it ever checks optionality.

- **A Procedure author can withdraw their own pending proposal.** `withdraw`
  moves a pending definition to the new terminal `withdrawn` status through the
  same receipted transition as accept/reject, at the proposing
  (`governed_write`) tier — withdrawing another actor's pending proposal is a
  review act and is refused below `graph_write` with a typed
  `ProcedureWithdrawalRefusedError` naming the rule. `reject` stays distinct as
  the reviewer's verdict with its required reason; a withdrawal's reason is
  optional, and the terminal status records which of the two happened. A
  withdrawn definition is not live, so its name is immediately free to
  re-propose, and the refusal to supersede a still-pending definition now
  points at the new verb instead of leaving authors to invent renamed variants.
  Available as `cruxible procedure withdraw`, the
  `cruxible_withdraw_procedure` MCP tool, and
  `POST /procedures/{procedure_id}/withdraw`.

- **`cruxible batch-direct-write` shows identity warnings again.** The command
  printed neither a dry-run's nor an applied write's `identity_hint` matches in
  its human output, so a batch duplicating an existing entity's declared
  identity looked clean at the terminal while the `--json`, HTTP and MCP
  results all carried the warning. The command now uses the shared result
  emitter, and the preview surfaces the same warnings the apply would.

- **The empty `server` extra is gone.** `fastapi`/`uvicorn` moved into the base
  dependencies some releases ago, leaving `cruxible[server]` an extra that
  installed nothing; the runtime Dockerfile still asked for it. Nothing about
  what gets installed changes — `pip install cruxible` has shipped the daemon
  either way — but `pip install "cruxible[server]"` now warns that the extra
  does not exist instead of silently resolving. Drop the `[server]` suffix.
  Whether the server stack should move back out of the base install is a 0.4
  packaging decision and is deliberately not attempted here.
- **Rejected writes now teach the caller how to fix them.** Four authoring
  error classes became self-correcting, each measured as wasted retries in an
  agent benchmark run:
  - Datetime rejections (`observed_at` and every other typed temporal field)
    echo the accepted format with a copyable example, on both the HTTP request
    validation path and the runtime API argument checks.
  - Contract rejections naming an unexpected or missing field also list the
    contract's declared fields with type and required/optional (sorted,
    truncated past 40 with a count), so procedure and workflow inputs can be
    fixed in one edit.
  - Dangling-endpoint rejections name the recovery available at the entry
    point that raised them: a batch direct write can carry the entity, an
    attestation cannot.
  - Procedure tier refusals name the provider whose `procedure_access` forced
    the effective tier, and list the `declared_tier` values that clear it.

- **MCP tool descriptions describe the loaded kit.** Query tools name the
  config's named queries; workflow and procedure tools name its registered
  providers and contracts (with a short field preview), so an agent discovers
  the authoring vocabulary from the tool surface instead of prompt
  enumeration. Lists are truncated with a total. Tool schemas do not vary by
  kit. The kit is resolved from local state only — `CRUXIBLE_MCP_KIT_CONFIG`,
  otherwise the sole registered local instance and only in local mode — so
  `tools/list` still answers with no reachable daemon, falling back to the
  static descriptions. A server pointed at a remote daemon describes only what
  `CRUXIBLE_MCP_KIT_CONFIG` names, never a local instance that merely shares
  the host.

- **The hosted runtime image has a repeatable GHCR publish pipeline.** A
  dispatchable workflow builds `deploy/runtime/Dockerfile` from a named
  reviewed commit — refusing to continue unless the checkout is exactly that
  SHA — and pushes it under the immutable tag
  `runtime-<version>-<sha12>` with OCI source, revision, version, and created
  labels. `latest` is never published or moved: an already-published tag is
  reused rather than rebuilt, only an explicit registry "absent" authorizes a
  push, and a tag whose image was built from a different revision fails the
  job. The run summary and job outputs carry the image digest, and a
  post-push job pulls that digest and runs the runtime image suite against
  the published artifact via the new `CRUXIBLE_RUNTIME_IMAGE_REF` test
  override. Deployments pin the digest, not the tag.
## [0.3.1] - 2026-08-05

- **Entity types can declare deterministic identity keys at write time.**
  `identity_hint` returns a structured same-type duplicate warning without
  blocking the write, `unique_by` rejects normalized duplicates while naming
  the existing entity ID (including identity-changing updates), and
  `id_pattern` enforces per-type ID conventions. The shared normalization
  NFC-normalizes, case-folds, trims and collapses whitespace, and deletes
  punctuation; direct add/batch `identity_warnings` surface through both HTTP
  and MCP results. Matching scans same-type entities only and does not merge or
  perform semantic matching.

- **Ontology inspection is authoring-complete.** The canonical ontology view
  now exposes compact config-like entity and relationship property contracts,
  configured write policies, and stored instance counts, so an agent can author
  valid writes from the view alone. The request and response envelope is
  unchanged; CLI and MCP guidance updated.

- **Invalid Procedure definitions return typed validation errors.**
  `propose_procedure` surfaces definition-shape failures as structured 400
  responses with field-path messages on both the HTTP and MCP surfaces,
  instead of opaque server errors.

- **Unknown-provider Procedure errors list the registered providers.** The
  rejection names the valid provider set (sorted, truncated past 40 with a
  count), so an agent can self-correct instead of retrying blind.

- **Procedure runtime reference failures are typed and auditable.** Accepted
  definitions that cannot resolve a step reference now return a structured 400
  `QueryExecutionError` naming the failing step and reference, while atomically
  finalizing the procedure run as `failed` with its failure receipt. Failures
  that escape a step handler without an identified reference are typed the same
  way but name only the step id and kind — no reference is guessed. Procedure
  previews also reject `returns` values that are not produced output aliases.

- **Demo states publish to GHCR as immutable OCI bundles.** The hosted
  runtime image packages ORAS 1.3.2, the state-ref catalog gains the
  `banking-crux-demo` alias, and the publication recipes publish one release
  bundle under a dated immutable tag and retag that exact manifest to
  `latest` via `oras cp`, so the two references can never diverge. Recipes
  document digest-equality verification and the never-republish-a-dated-tag
  rule.

- **Registered source evidence now has compact, server-minted citation
  handles.** Registration, source-artifact list/get responses, and canonical
  `register_source_artifacts` workflow output expose stable revision and chunk
  handles. Relationship and governed-group writes accept `citation_handles`
  beside the unchanged explicit `source_evidence` form; Cruxible resolves them
  to the same full revision-pinned `EvidenceRef` before mutation guards run and
  computes artifact/chunk hashes from the registration. Handles are never
  floating aliases: superseded handles fail as `stale`, and unknown or
  digest-colliding handles fail as `unknown` or `ambiguous` rather than being
  dropped or guessed. Evidence is attached only when a write explicitly passes
  a handle.

## 0.3.0 — 2026-07-29

### Changed (BREAKING)

- **The `wiki-to-state` skill and synthetic wiki-import demo are removed.**
  Their corpus-conversion framing encouraged broad restatement of documents as
  graph state. Markdown remains a supported, content-hashed source-artifact
  format, and `scripts/import_markdown.py` remains as a deterministic batch
  registration helper; only operational claims and procedures that need an
  explicit lifecycle or executable consequence should be promoted from source
  evidence into governed state.

- **Claim feedback now uses `accept` instead of `approve`** across the CLI
  (`feedback record`, `feedback from-query`, and batch item actions), MCP tool
  schemas, HTTP request models, service inputs, and client contracts. During
  0.3, `approve` remains a deprecated input alias: it emits the standard
  structured warning and delegates to `accept`; it is removed in 0.4.0. New
  feedback rows store `accept`, while historical 0.2.x rows containing
  `approve` remain readable. The stored relationship review status remains
  `approved`; this is a public verdict rename, not a storage-status migration.

- **The `flag` feedback action is removed from the live write vocabulary** —
  from the canonical vocabulary on every surface (service, CLI
  `feedback --action`, MCP tool schema, HTTP request models, client contracts).
  As shipped it un-approved an edge to
  `pending` while storing no annotation, destroying the reviewer's actual
  signal at the moment it was given. Historical `flag` rows written by 0.2.x
  instances remain fully readable (the stored-record vocabulary still admits
  them; they render and move nothing). Submitting `flag` now refuses with a
  teaching message. During 0.3 it remains accepted as a deprecated refused
  alias so old callers receive the structured `{surface, replacement,
  removal_version}` warning rather than a schema-level unknown-value error; the
  alias never reaches a mutation and is removed in 0.4.0.
  **Migration:** record a doubt with
  `cruxible attest record --stance contradict` (MCP: `cruxible_attest`) — it stores
  the observation, its evidence refs, and its actor without touching review
  status; adjudicate with `accept`/`reject`/`correct`. Note the tier
  consequence: every remaining feedback action requires `GRAPH_WRITE`, so no
  feedback action completes at the `GOVERNED_WRITE` floor any more.

- **The self-declared `human`/`agent` axis is retired**: `FeedbackRecord.source`,
  `OutcomeRecord.source`, `GroupResolution.resolved_by`,
  `CandidateGroup.proposed_by`, `DecisionRecord.opened_by`, and
  `make_group_proposal`'s `proposed_by` were all caller-supplied, defaulted to
  `"human"`, and were never reconciled with `actor_context.actor_type`. They were
  not inert: the feedback and outcome profiles require a `reason_code` only for
  non-human writers, so an agent could skip the accountability rule written for
  it simply by declaring itself a person. Every one of those declarations now
  carries no signal: the matching `source` / `proposed_by` / `resolved_by` /
  `opened_by` parameters are dropped from the service functions and the runtime
  facade outright, while the MCP tools, the HTTP request models, the CLI
  (`--source`, `--opened-by`), and the client accept them as deprecated inputs
  that are ignored with a warning through 0.3 (removed 0.4.0 — see
  *Deprecated*). Readers derive the value from the actor context.

  The READ-side field names survive as DEPRECATED derived projections (see
  *Deprecated* below): `FeedbackRecord.source`, `OutcomeRecord.source`,
  `GroupResolution.resolved_by`, `CandidateGroup.proposed_by`, and
  `DecisionRecord.opened_by` are re-emitted, computed from
  `derived_actor_kind(actor_context)`. What is gone is the ability to DECLARE
  them. The retired request fields are accepted and ignored with the standard
  `{surface, replacement, removal_version}` warning rather than rejected.
  During 0.3 the removed parameters and hidden CLI flags remain deprecated
  input aliases across Python, CLI, MCP, HTTP, and client surfaces; their values
  are never honored, and the aliases are removed in 0.4.0.

  The `reason_code` requirement now keys off the derived kind and applies to
  everything that is not a resolved human — including `"unknown"`, because an
  unattributed write is absence of evidence, not evidence of a person.
  `RelationshipReviewSource` gains `"unknown"` for the same reason.

  **Migration:** drop the retired arguments from every call; supply an
  `actor_context` instead (auth-on daemons derive one from the credential;
  auth-off daemons default to the declared local operator). Kits declaring
  `proposed_by` on a `make_group_proposal` step must remove it — the step spec
  forbids extra keys. Persisted rows are unaffected: the SQL columns survive as
  denormalized projections written from the derived value.

  **Contract fields removed:** `FeedbackFromQueryInput.source`; the
  `FeedbackSource`, `GroupProposedBy`, and `GroupResolvedBy` type aliases.
  `StateHealthGroupsSection.auto_resolved_count` is superseded by
  `withdrawn_count` but stays on the contract as a deprecated always-0
  projection.

- **`auto_resolved` is retired as a group status**: it was a dead-end label. No
  code path transitioned a group out of it, no edges were created, no resolution
  row existed, and because `find_pending_group` and the pending unique index both
  key on `pending_review`, an auto-resolved group was invisible to the next
  proposal of the same signature — which therefore inserted a DUPLICATE pending
  row instead of rewriting it (`wi-group-auto-resolve-bug`; auto-resolve is
  enabled in shipped kits). Auto-resolution now runs the real approve transition:
  same receipt, same edge provenance, same resolution row as a reviewer-driven
  approve, marked `resolution_source="auto_resolved"`. `propose_group` returns
  `status="resolved"` with a `resolution_id`.

  Applying edges is `GRAPH_WRITE` while proposing is `GOVERNED_WRITE`, so a
  proposer below that tier does not escalate itself: the group stays in
  `pending_review` and the result carries `auto_resolve_deferred_reason`. The
  same happens if the approve itself is refused (a member fails validation, a
  guard rejects it) — the proposal does not fail, and the reason travels on the
  result.

  **Contract change:** `GroupStatus` gains `withdrawn`; `GroupResolution` gains
  `resolution_source`. `auto_resolved` stays in `GroupStatus` as a DEPRECATED
  read-only member (see *Deprecated*) — shipped 0.2.x kits wrote such rows and
  they must still load. They are NOT migrated to `withdrawn`: nobody withdrew
  them, and minting that act would fabricate a governance event that never
  happened. They are terminal, and `resolve_group` refuses them.

- **An empty-delta re-propose withdraws its pending group instead of deleting
  it**: under the default `pending_refresh_mode="replace"`, a re-propose that
  produced no delta used to DELETE the pending group and every one of its
  members, erasing governance history and leaving any receipt naming that
  `group_id` joined to nothing. The group is now marked `withdrawn` with its
  members intact; `withdrawn` sits outside the pending unique index, so the
  signature is free for a later proposal. The receipt operation type is
  `group_withdraw` (was `group_clear`; the old literal stays readable, see
  *Deprecated*). `propose_group` also accepts an optional
  `expected_pending_version`, the same optimistic guard `resolve_group`
  requires — now carried on the HTTP request model, the MCP tool, and
  `cruxible group propose --expected-pending-version`, not only the client.

- **Approve no longer moves trust**: a new approval CARRIES the signature's trust
  posture — status, reason, and the actor who set it — forward verbatim. It used
  to launder a reviewer's receipted `invalidated` into `watch`, twice (once when
  the resolution was created, once again at confirmation), discarding the
  judgement without a receipt, an actor, or a reason. Under
  `auto_resolve_requires_prior_trust: trusted_or_watch` that also silently
  re-armed auto-resolution for the very thesis a reviewer had just invalidated;
  under the `trusted_only` default it merely lost the reason. Trust changes only
  through the receipted `update_trust_status` verb.
  `GroupStore.confirm_resolution` no longer takes a `trust_status` override.

- **Config mutations and snapshot creation move up a tier**: `add_constraint` and
  `add_decision_policy` are ACTIVE CONFIG — once saved they adjudicate every
  later query and workflow, which is the authority `reload_config` carries — so
  both require `ADMIN`. `create_snapshot` MOVES the instance head, invalidating
  every outstanding state-pull apply guarded on the previous one, so it requires
  `GRAPH_WRITE`. All three now mint receipts (`config_add_constraint` and
  `config_add_decision_policy` carry pre/post config digests; `snapshot_create`
  names the head it moved from and to) and thread the resolved actor, which the
  facades previously computed and discarded.

- **Feedback adjudication requires `graph_write`**: `feedback accept`,
  `reject`, and `correct` decide a claim's fate — they make a non-live
  edge live, or retract one — so they now require `GRAPH_WRITE` even
  though the `cruxible_feedback` / `_batch` / `_from_query` tools
  themselves stay at `GOVERNED_WRITE`. Previously a single
  `governed_write` actor could stage an edge (attestation on an absent
  claim, or a `pending` write) and then accept its own proposal, reaching
  a live approved claim on a `proposal_only` type with no reviewer above
  it. The tools stay callable at `governed_write` so canonical actions reach a
  receipted `PermissionDeniedError` (HTTP 403) naming the required tier, but no
  feedback action completes at that floor. The former `flag` exception is now
  only a deprecated compatibility input; it refuses with the structured
  replacement warning on every write tier.

  **Migration:** any caller that accepts/rejects/corrects with a
  `governed_write` credential must present a `graph_write` one. This also
  overrides a type's config-declared `write_tier: governed_write` for
  those three actions — a type owner may lower who *direct-writes* their
  type, not who *adjudicates* claims on it. Auth-off local use is
  unaffected (the local default is `admin`).

- **Group resolution is gated at the service seam too**: the exported
  `service_resolve_group` now re-asserts `GRAPH_WRITE` inside its own
  mutation-receipt scope, so a direct library caller cannot reach the
  transition (and, with `stamp_existing`, bless a pending edge) below the
  tier the `cruxible_resolve_group` tool has always required. No change for
  MCP/HTTP callers; the refusal is a receipted `PermissionDeniedError`
  (HTTP 403).

- **`CRUXIBLE_REFUSE_DIRECT_WRITES` now spans the feedback channel**: while
  the kill-switch is set, the feedback actions that move an edge *into*
  accepted state (`accept` / `correct`) are refused alongside the direct
  write verbs, so freezing live writes can no longer be walked around via
  feedback. `reject` stays available because it moves an edge *out* of live
  state. The deprecated `flag` compatibility input refuses independently and
  never reaches this kill-switch.

- **Four MCP tools now return an object-rooted `{"result": ...}` envelope**:
  `cruxible_query`, `cruxible_query_inline`, `cruxible_list_queries`, and
  `cruxible_inspect_entity` each return a UNION of contract models, which
  derives to an `anyOf` at the schema ROOT. The MCP specification requires a
  tool's `outputSchema` to be object-rooted, and strict clients reject an
  `anyOf` root outright. The previous schema papered over this by pinning
  `"type": "object"` beside the `anyOf` root — a lie about a schema that had no
  `properties` and validated as an alternation. The union now sits under a
  required `result` property, which is both the correct shape and the shape
  FastMCP already generated for `cruxible_state_diff`, so all five union tools
  share one convention.

  The envelope applies to **both** halves of the tool response: the
  `structuredContent` object and the JSON in the text content block. Payloads
  inside `result` are byte-identical to what the handler produced before — only
  the nesting changed.

  **Migration:** read `payload["result"]` where you previously read `payload`.

### Added

- **Attestations: an observation channel separate from adjudication.**
  `cruxible attest record|list|queue|resolve` (MCP `cruxible_attest*`, HTTP
  routes, client methods) records one actor's dated, immutable observation
  about one claim tuple — stance `support`/`contradict`/`unsure`, with
  evidence refs and a note — without touching the claim's review status.
  `support` on an absent tuple creates a pending claim when both endpoints
  exist; `contradict`/`unsure` refuse to conjure the claims they dispute.
  `attest queue` surfaces live claims with open current-content
  contradictions; `attest resolve` appends a reviewer disposition
  (`upheld`/`corrected`/`invalidated`) while the original observation stays
  intact. Writes take an optional `idempotency_key` (actor + tuple scoped)
  for safe retries. This is the replacement the removed `flag` action points
  at: doubt becomes recorded signal instead of destroyed review state.

- **Resolution contracts: commit to the outcome before the acceptance.**
  `cruxible outcome open|resolve|dispose|list|due` (plus MCP/HTTP/client
  surfaces). `outcome open` declares, on a not-yet-accepted subject, what
  result would count — a free-text criterion, a check time, an expiry, and a
  pinned measurement (a named query frozen at definition digest AND execution
  options, or a set of attestations). Contracts are activated only by a
  `requires_resolution_contract`-guarded acceptance; a contract nothing
  activates expires unanswered. `outcome resolve` records
  `satisfied`/`contradicted`/`indeterminate` under evidence-clock discipline
  (the resolving receipt's or attestation's own timestamps settle timing,
  never the caller's word; a drifted measurement query leaves only
  `indeterminate`). One standing resolution per contract; `outcome dispose`
  upholds or overturns, an overturn re-opening exactly one further answer.
  `outcome due` is the attention surface (`due`/`overdue`/`contradicted`).
  The legacy `outcome record`/`outcome profile` functions are deprecated
  toward this (see *Deprecated*).

- **The loop surfaces are public HTTP contract.** All 22 previously hidden
  routes — procedures, attestations, outcome contracts, lifecycle verbs, and
  state diff — are exposed and pinned in the `http_surface` snapshot, and
  `cruxible-client` 0.3.0 ships a method for every one of them with its core
  pin aligned. What shipped as internal loop machinery during 0.2 is now
  surface area with compatibility obligations.

- **`cruxible kit repin`: first-class acceptance of intentional kit edits.**
  Editing a materialized kit used to strand the instance behind a digest
  mismatch unless `CRUXIBLE_KIT_DEV_RESOLVE=1` waved every check through.
  `kit repin` recomputes and re-records the runtime digest for a deliberate
  edit, making "I meant to change this kit" a receipted acceptance rather
  than an environment variable; the env override remains for CI.

- **Structured deprecation mechanics.** A dependency-free registry now owns the
  common `{surface, replacement, removal_version}` warning shape. CLI aliases
  emit one stderr line, MCP results use an existing `warnings` field or an
  additive `deprecation_warnings` key, and HTTP responses carry a `Deprecation`
  header (plus a body entry only for contracts that already expose `warnings`).
  `DEPRECATIONS.md` is the removal schedule, guarded against registry drift.

- **An agent-local working set: opt-in, non-authoritative read cache.**
  With capture enabled (`--ws` on supported `--json` reads, or
  `CRUXIBLE_WORKING_SET=1`), every entity and edge a read returns is also
  appended, in the compact profile, to a per-instance JSONL file under
  `~/.cruxible/working-set` — so re-finding a fact costs a grep instead of a
  re-query. Records carry the `read_revision` and config digest they were
  captured at; `cruxible ws status|verify|refresh|clear|path` manage the
  cache with honest freshness classification (fresh/stale/unknown — missing
  coordinates are never fresh). Credential-scoped instance keys keep
  different bearers' caches separate, the whole path chain is
  symlink-refusing and permission-tightened, and no write path or other
  command ever reads the cache. An opt-in prototype: records are hints to
  re-verify, never proof.

- **Working-set capture fidelity + control-plane catalog.** The agent-local
  working set gains persisted activation (`cruxible ws enable|disable` in
  the CLI context; precedence `--ws` > `CRUXIBLE_WORKING_SET` > persisted),
  a deterministic digest-stamped `catalog.jsonl` (`ws catalog`, regenerated
  by `ws refresh`) indexing entity types, relationship types, named queries,
  and state-held governed procedures, projection-preserving capture
  (explicitly projected scalar fields survive, bounded at 64 keys; edge
  corroboration retained), and one `config_status` read per process instead
  of per capture. Supersede merges props ONLY when both records carry the
  same concrete revision and config digest — cross-coordinate supersede
  replaces wholesale so stale values are never stamped fresh. **Upgrade
  note for 0.3 pre-release dev builds only:** working-set records captured
  on a build between the initial fidelity merge and the same-coordinate
  guard could carry merged stale fields that verify fresh; run
  `cruxible ws clear` once per affected context (the verb operates on the
  current context only; no released version wrote such files).

- **The KEV kits adopt the 0.3 mechanics.** `kev-triage` gains a
  `TriageDecision` type carrying the `outcome_tracking` convention and the
  first shipped `requires_resolution_contract` mutation guard: accepting a
  decision that tracks its outcome refuses until a resolution contract has
  committed, in advance, to what result would count. `not_applicable`
  remains an explicit opt-out, and `outcome_tracking` is frozen at proposal
  time so the accepting write cannot flip it past the guard. Two named
  queries land with it — `exposed_services` (from one CVE, traverse
  product → host → service: candidate reachability/blast radius as an
  auditable PATH — posture edges decorate the rows but do not filter them,
  so the posture-filtered work queues remain
  `asset_vulnerability_postures_requiring_action` and `owner_patch_queue`)
  and `open_triage_queue` (decisions still awaiting a reviewer, the read
  that pairs with the contract queues). `kev-reference` now registers the CISA
  KEV feed snapshot as the revisioned source artifact `cisa_kev_catalog`
  and pins every reference claim's evidence to `cisa_kev_catalog@{revision}`
  with a heading-path locator, so "which settled decisions cite evidence
  that has since changed" is a lookup rather than an investigation.

- **`register_source_artifacts` reports the revisions it wrote.** The step
  output gains `revisions` (`{artifact_id: artifact_revision_id}`), which is
  what lets a later step in the same workflow stamp `{id}@{ordinal}` onto
  the evidence refs it mints. Without it a workflow could only cite the
  LOGICAL artifact id, and an unpinned ref dereferences against whatever
  revision happens to be current — the exact silent staleness the revision
  pin exists to prevent. `source_artifact_evidence_ref` gains matching
  `artifact_revision_id` and `heading_path` arguments so kits spell the pin
  and the revision-stable locator the same way.

- **Opening a resolution contract requires an outcome guard on the
  subject's type**: `outcome open` (and its MCP/HTTP equivalents) refuses
  unless the config declares a mutation guard whose condition is
  `requires_resolution_contract` (compact sugar
  `require: {resolution_contract: true}`) and whose `entity_type` is the
  subject's. A contract opened on an uncovered type was provably inert —
  activation intents are minted only inside guard evaluation, so it could
  never be activated by an acceptance, appeared in no attention queue,
  and silently expired unanswered. The receipted refusal names the guard
  to declare. Coverage is checked at the type level only (a guard's
  `where` clause reads the candidate at write time and cannot be
  evaluated at open, so a guard scoped to a subset of the type counts as
  coverage), and idempotent replays of contracts opened while a guard
  existed stay replayable if the config later drops the guard.

- **`config validate` lints outcome-guard coverage**: validation now emits
  a WARNING when an entity type declares an `outcome_tracking` property
  and no `requires_resolution_contract` guard covers that type — the
  config says the type's decisions are outcome-tracked while nothing
  enforces it. A warning rather than an error: a config with no contracts
  at all is fine, and the adoption property may legitimately land a
  release before the guard. `outcome_tracking` is the adoption
  convention this release introduces (the guard teaching messages spell
  it); a kit expressing the same adoption choice under another property
  name is out of the lint's reach by design, where the guard's `where`
  clause is the source of truth.

- **Claims have a stable identity (`claim_id`)**: edges now carry a minted,
  opaque, immutable `claim_id` that survives pull-apply, snapshot/clone,
  publish→pull, and backup/restore. `edge_key` is demoted to what it always
  was — a per-load key, the wire disambiguator, and the ordering token — and
  is no longer identity. `claim_id` is exposed additively on edge payloads and
  accepted as an optional target disambiguator on attestation and feedback
  targets, where it takes precedence over `edge_key`; supplying both with
  disagreeing values is refused rather than silently resolved.

  **Upgrade notes.** A storage migration (`0004_claim_identity`) rebuilds
  `graph_relationships` around the new key on first open; it is atomic and
  lock-serialized, so a concurrent reader sees the old schema or the new one,
  never a half-upgraded table.

  **One-time working-set duplicate.** The working set is a persistent JSONL
  cache that used to dedupe on `edge_key`. It now dedupes on `claim_id` when
  present. Entries cached BEFORE the upgrade carry no `claim_id`, so an edge
  that is re-added after the upgrade can appear twice in the working set until
  its next refresh — once under the old `edge_key` identity and once under its
  claim identity. This is cosmetic, affects only the local cache (never graph
  state, receipts, or query results), and self-heals on the next working-set
  refresh; `cruxible ws refresh` clears it immediately.

  **Backup format 2.** New backups write their manifest as
  `backup-manifest-v2.json` rather than `manifest.json`, so a pre-identity
  Cruxible refuses the artifact at verification (as a missing required file)
  instead of installing a state database it cannot read. Backups written by
  earlier versions still restore normally.

  **Repairing a damaged upstream.** Re-applying the release an overlay already
  tracks is now refused as a no-op, so the documented repair for a locally
  damaged materialized upstream moved behind an explicit flag:
  `cruxible state pull-preview --repair` then
  `cruxible state pull-apply --repair --apply-digest ...`. Repair preserves
  claim ids.

- **Compact query payloads shed derivable include bytes.** Under
  `profile="compact"` only: configured-but-empty include aliases are omitted
  from query rows, retained include envelopes drop fields derivable from the
  map key, item list, or defaults (`exists`, null `limit`, false
  `truncated` — cardinality and counts stay explicit), and the graph layout
  interns repeated non-empty include maps into a top-level `include_sets`
  table that result refs index by integer. A deterministic five-result
  equivalent shrank 77.8% (7,895 → 1,751 bytes). Standard and full profiles
  are byte-identical to 0.2.x; the only shared-contract change widens graph
  `includes` to `dict | int`, which still accepts every prior payload.

### Security

- **MCP `tools/call` bypassed tool curation AND permission mode at the protocol
  seam.** The advertised surface was filtered only where in-process callers
  looked: `tools/list` returned the curated catalog, but the low-level
  `tools/call` handler dispatched straight into the FastMCP tool manager. Any
  client that knew a tool name — the names are public — could invoke a tool the
  server had excluded, regardless of `CRUXIBLE_MCP_PROFILE`,
  `CRUXIBLE_MCP_TOOLS`, or `CRUXIBLE_MODE`, because
  `advertised_tool_names()` is the only place either filter is applied to the
  tool surface.

  **Precise escalation.** LOCAL execution was still refused in depth:
  `runtime.api` calls `check_permission` inside every gated operation, so a
  local-mode call landed on that floor and a read-only server stayed read-only.
  The REMOTE dispatch path had no equivalent floor. All 92
  `_dispatch_remote_or_local` call sites forward to the HTTP client without any
  local permission check — there is not a single `check_permission` call in
  `mcp/handlers.py` or `mcp/tools.py`, and the remote branch never enters
  `runtime.api`, which is where the mode is enforced. The daemon authorizes
  what its own credential permits. So an MCP server started at
  `CRUXIBLE_MODE=read_only` and pointed at a `graph_write` or `admin` daemon
  could execute writes over the wire; the client-side mode that was supposed to
  hold that line was never consulted.

  The gate now sits on `ToolManager.call_tool`, the single chokepoint both the
  protocol handler and `FastMCP.call_tool()` reach, so the two seams cannot
  drift apart. Refusals name the tool, the reason (profile / allowlist /
  permission mode), and the environment variable that widens the surface.
  Regression coverage drives a real `ClientSession` over the wire rather than
  calling `list_tools()` in process, which is precisely why the original bug
  went unseen. Because the gate wraps private FastMCP internals,
  `validate_runtime_tools()` now pins those seams' signatures and asserts the
  wrappers are installed, so an `mcp` package bump fails at startup with a
  named reason instead of silently un-wrapping a security gate.

### Fixed (governance)

- **A withdrawn group can no longer be resurrected.** `resolve_group` accepted
  any status that was not `resolved`, and withdrawing PRESERVES the proposal and
  its members (that is the point of withdrawing rather than deleting) — so the
  preserved proposal stayed approvable by id afterwards, including once a fresh
  pending group for the same signature existed and had been reviewed on its own
  terms. Resolve now takes an allowlist: `pending_review` only, plus `applying`
  for an approve retry. Every other status is terminal.

- **Overlapping pending groups all see a direct-write conflict.**
  `find_pending_groups_for_tuples` collapsed same-tuple matches to the newest
  group, so a newer (or decoy) group absorbed the whole interaction: it alone was
  annotated with the conflict record and had its `pending_version` bumped, while
  an older group claiming the same edge stayed at the version its reviewer had
  read. That reviewer's `expected_pending_version` guard then never tripped and
  their approve went through against state that had already moved. Every live
  group claiming the tuple is now returned, annotated, and bumped.

- **Governed write-verb names are refused at the public direct-write seam.**
  `provenance_source` is caller-supplied on `add_relationships` /
  `batch_direct_write`, and the chokepoint EXEMPTS `workflow_apply` and
  `group_resolve` from the `proposal_only` refusal — so naming one let a bare
  direct write create brand-new `proposal_only` relationships and write
  `proposal_only` entities with no proposal, no workflow, and no reviewer in the
  act. (The content-binding refusal shipped earlier in this batch only covered
  rewrites of an already-approved EDGE.) Those names are now reserved: the public
  entries raise a receipted `GovernedSourceSpoofRefusedError` (HTTP 403). The
  genuine governed paths are untouched — group resolution and workflow apply call
  `apply_entity` / `apply_relationship` directly and never route through these
  entries.

  **Migration:** a caller passing `provenance_source="workflow_apply"` or
  `"group_resolve"` to a direct-write verb must pick a source that honestly
  describes the write, or go through `group propose` / the canonical workflow.

- **`workflow_apply` marks group-approval drift too, and the marker now reports
  CURRENT divergence.** A canonical workflow apply is a legitimate governed write
  and is not refused when it changes a group-approved edge — but it never routed
  through the direct-write group-interaction detection, so it overwrote approved
  content leaving no trace on the edge at all. Detection and stamping moved to a
  shared `graph/group_drift.py` that both write paths use.

  RULING (maintainer, 2026-07-25) on the marker's semantics, applied to both sites:
  `group_approval_drift` reflects divergence RIGHT NOW. It is recomputed against
  the approved content on every write and DROPPED when the content fully matches
  the approval again; a partial revert lists only the properties that still
  diverge. The approved baseline is still carried forward across writes (so the
  record says what the GROUP approved, not what the edge said last time). The
  previous accumulate-only behavior left a permanent stain: an edge that had been
  edited and then exactly restored still read as drifted forever. History of each
  excursion lives in receipts, not in live state.

- **Re-approving an edge makes the newly blessed content the drift baseline.**
  The third write path for the marker is `resolve_group --stamp-existing`, which
  blesses a surviving edge with the approving group's review and provenance. It
  copied the assertion with only `review` replaced, so a marker raised under
  group A survived group B's approval verbatim: the edge reported drift against
  a group that no longer owned it, over content B had just signed off on. The
  marker is now cleared on re-approval, which is the same ruling as above —
  divergence is measured against the NEWEST approval. (Approval never applies a
  proposed property set over a surviving edge; a member whose tuple is already
  live is skipped, so the blessed baseline is always the edge's current content.)

- **Decision-record terminal transitions are race-safe, and the raw setter is
  private.** `update_record`'s "is it still open?" check lived only in a
  preceding SELECT, so two writers on separate connections could both read
  `open` and both UPDATE — SQLite serializes writers, not read-then-write pairs.
  The loser silently overwrote the winner's terminal state, leaving a record
  whose status contradicted its own event log. The predicate now lives in the
  UPDATE (`AND status = 'open'`) with a rowcount refusal. The method is also
  renamed `_close_record` and removed from `DecisionStoreProtocol`: it was public,
  so any holder of a store handle could flip a record's status with no matching
  terminal event. `finalize_record` / `abandon_record` are the only paths.

- **Evidence refs pin the artifact revision they were made against.**
  `EvidenceRef` retained only the LOGICAL `artifact_id`, and dereference always
  resolved to the CURRENT revision — so a citation made against revision 1
  silently returned revision 2's text once the document was re-registered, even
  though revision 1's chunks, manifest, and archived bytes were all still stored.
  `EvidenceRef` and `SourceEvidenceInput` gain an optional `artifact_revision_id`
  (`{source_artifact_id}@{revision}`), which `resolve_source_evidence_refs` now
  stamps at citation time; `dereference_source_evidence` reads revision-scoped
  when pinned. Additive: old refs carry no revision and still work, falling back
  to the current one — but the result says so via `revision_unpinned` rather than
  letting a caller infer it from a matching hash. Exposed on the HTTP route, the
  MCP tool, the client, and `cruxible source dereference --revision`.

- **Config mutations are undone if their receipt does not commit.**
  `add_constraint` / `add_decision_policy` replaced the YAML immediately, while
  the receipt only became durable when the mutation-receipt boundary committed on
  exit — so a commit failure rolled back SQLite and left the ACTIVE rules changed
  with nothing naming who changed them. The prior bytes (and config provenance)
  are captured and restored on any failure inside the boundary.

- **Source-artifact drift history is no longer erasable by restoring the file.**
  `record_content_drift` cleared both stored fields on a clean read, so an
  artifact that was altered and then put back read as pristine — invisible to
  exactly the reader who needs it, someone auditing whether the evidence behind a
  decision was tampered with. Current drift state still clears (a stale marker on
  a restored file would misreport the evidence base), but a sticky
  `first_drift_observed_hash` / `first_drift_observed_at` pair is written once on
  the first drift and never cleared. Additive columns, migrated in place.

- **Replaying a pinned citation no longer manufactures a tamper record.** A
  revision-pinned dereference of a SUPERSEDED revision under the default
  `manifest_only` retention fell through to the artifact's local path — which now
  holds the NEWER revision's bytes. The hash mismatch was guaranteed and meant
  nothing, but the read reported `drifted` and recorded it, permanently stamping
  the sticky `first_drift_observed_hash` / `_at` pair on a revision nobody had
  touched. `DereferenceStatus` gains `revision_bytes_not_retained` for this case
  and no drift is recorded. Archived revisions are unaffected: their bytes are
  retained and still replay as `available`.

  **Migration:** a caller switching on `status` should treat
  `revision_bytes_not_retained` as "cannot serve this revision's bytes" (like
  `unavailable`), NOT as evidence of tampering. Register with
  `source_retention="archive"` when pinned citations must stay replayable.

### Documented

- **Under auth-on, every credentialed actor derives to `agent`** (maintainer
  ruling, 2026-07-25). A runtime credential is a `service_account`, so there is no way to
  be a human on an auth-on daemon today — and that is not an exemption: an actor
  deriving to `agent` owes a `reason_code` wherever a feedback or outcome profile
  requires one of non-human writers. Human-typed credentials (established at mint
  time, not declared per request) are the future path; the retired self-declared
  `human`/`agent` axis is not reopened. Recorded in
  `docs/runtime-auth-and-agent-roles.md`.

### Deprecated

Deprecate-then-remove applies to every shipped surface: these all still work,
each is annotated `Deprecated:` at its definition, and all are scheduled for
removal in the release after 0.3.

- **`GroupStatus` keeps `auto_resolved` as a read-only member.** Nothing writes
  it any more, but shipped 0.2.x kits (auto-resolve is enabled in them) persisted
  rows with it. Dropping the literal made `_row_to_group` raise on every
  list/get that touched one, so a single legacy row bricked group reads for the
  whole instance immediately after upgrading. Legacy rows are terminal and
  filterable (`cruxible group list --status auto_resolved`) so an operator can
  find them; nothing transitions them and nothing recreates them.
- **`OperationType` keeps `group_clear`.** Renamed to `group_withdraw`, never
  written again, but 0.2.x receipt stores hold rows carrying the old value and
  `get_receipt` raised on every one of them. A rename must not make an audit
  record unreadable.
- **Derived actor-kind projections re-emitted under the old field names.**
  `FeedbackRecord.source`, `OutcomeRecord.source`, `GroupResolution.resolved_by`,
  `CandidateGroup.proposed_by`, and `DecisionRecord.opened_by` return as
  computed, read-only values from `derived_actor_kind(actor_context)` — exactly
  what the matching SQL columns already store. Declaring them is gone; reading
  them is not. Read `actor_context` instead.
- **Retired declared-actor REQUEST fields are accepted and ignored.** Sending
  `source` / `proposed_by` / `resolved_by` / `opened_by` to a mutating surface
  emits the standard structured deprecation warning instead of rejecting or
  silently dropping the value. It is never honored — the kind is derived from
  `actor_context`.
- **`StateHealthGroupsSection.auto_resolved_count` returns, always 0.** An honest
  zero: no path can grow that bucket any more. Read `withdrawn_count`.

### Fixed

- **Two KEV goldens were permanently unstable.** The golden
  cross-section's generated-id normalizer matched a 12-hex-character
  suffix, but claim ids mint 16, so raw `CLM-<uuid4>` values passed
  straight through into byte-compared golden files
  (`asset_exposure_workflow.json`,
  `exposure_reconciliation_workflow.json`). Those two files could not
  match on any re-run, and the resulting churn read as real drift on
  every regeneration. The pattern now accepts a 12-16 character suffix
  and claim ids tokenize as `<CLAIM_N>`. Test-support only; no runtime
  behaviour changes.

- **The MCP tool listing no longer depends on the daemon.** A missing or
  invalid transport (`CRUXIBLE_REQUIRE_SERVER` set with neither
  `CRUXIBLE_SERVER_URL` nor `CRUXIBLE_SERVER_SOCKET`, or both set at once)
  aborted `create_server()`, so the MCP process died before it could answer
  `tools/list` and agent hosts saw an empty surface or hung waiting for one.
  The listing is now static — built from local metadata at construction, never
  touching a call path — and the transport failure is carried to the call that
  actually needs the daemon. Those refusals teach: what to set, how to start a
  daemon, and that a static listing is not evidence the daemon is reachable.

- **Acceptance binds content**: a group approval accepts an edge's PROPERTIES,
  not merely its existence. A later direct write that changes a group-approved
  edge's content is now refused on `proposal_only` types (with a message naming
  the approving group and pointing at the proposal rail) and stamped with a
  receipted drift marker on ordinary types, where facts legitimately change. A
  content-identical write is neither refused nor marked.

- **Direct-write conflict records are append-only and attributed**: a second
  conflict on the same tuple used to REPLACE the first, destroying the earlier
  `detected_at` and `receipt_id` — the record of how many times live state moved
  under a proposal. Records now append and carry the acting actor context. More
  importantly, `update_group_analysis_state` now bumps `pending_version`, so the
  reviewer's `expected_pending_version` guard actually trips: a resolve issued
  against the pre-conflict view used to sail straight through the one mechanism
  that says "the group changed during your review".

- **Provenance backfill no longer claims the toucher's channel**: touching an
  edge that carried NO provenance used to stamp the touching channel as the
  edge's ORIGIN, asserting a provenance the edge never had and turning "we do
  not know where this came from" into a confident, false claim. Such edges are
  now marked `source="unknown_backfilled"` with the touching channel recorded
  separately as `touched_by`.

- **Decision records are append-only and receipted**: `save_record` was a
  full-row upsert, so a finalized record could be silently rewritten back to
  `open`; and because `append_event` refuses once a record is closed while
  finalize/abandon transitioned FIRST, the terminal event for the closing act
  itself could never be recorded. Records are now insert-only with an explicit
  reopen refusal, the terminal event is emitted before the status guard, create/
  finalize/abandon mint receipts, and a failed event append is surfaced on the
  result instead of being swallowed into a log line.

- **Execution traces and source artifacts are insert-only**: a duplicate
  `trace_id` used to silently REPLACE the evidence that a prior provider
  execution happened; traces now refuse it and carry an `actor_context`.
  Registering a source artifact under an existing id used to rewrite the
  manifest that prior evidence refs were pinned against — it now writes a new
  revision with a supersedes pointer, closes the duplicate-check TOCTOU by
  holding the guard inside the write boundary, mints a receipt, and PERSISTS
  detected content drift instead of recomputing and forgetting it on every read.

- **Pending proposals are no longer clobbered**: a plain non-pending write
  onto a tuple whose edge is still `pending` used to resolve as an update
  and silently replace the proposal's properties in place while a reviewer
  was adjudicating it. It is now refused at the single relationship
  chokepoint with `PendingEdgeWriteRefusedError`
  (`pending_edge_write_refused`, HTTP **409**), so every write path —
  single, batch, typed lifecycle write, and canonical workflow apply —
  inherits it. The message names both exits: withdraw/re-propose through
  the pending path, or resolve the proposal through the review machinery
  first. Pending-onto-pending is unchanged (still the create-only rule),
  and post-acceptance updates work exactly as before.

  **Preview boundary:** `dry_run` previews raise these refusals with
  identical semantics but are excluded from the receipt guarantee — receipts
  record what happened, not what was previewed, and a preview persists
  nothing. This is the existing dry-run convention, unchanged here.

## 0.2.8 — 2026-07-21

### Added

- **Gate evaluation receipts**: every `gate check` mints a daemon-side
  `gate_evaluation` receipt inside one write transaction — gate, kind,
  candidates, per-candidate outcomes with satisfying entity IDs, verdict,
  and the observed `(instance_id, read_revision)`; refused evaluations
  (exit-2 paths) are receipted with the reason. Evaluation observes a
  single revision (concurrent mutations wait rather than splitting the
  verdict). New server-side check endpoint
  (`POST /api/v1/{instance_id}/gates/{name}/check`) plus a typed client
  method; CLI candidate sourcing, output, and exit codes unchanged.
- **Loud write targets**: every mutating CLI verb prints a one-line
  stderr target (`instance @ transport`) with provenance markers for
  remembered-context vs explicit flags. JSON stdout stays clean; reads
  stay silent.
- **Write-verb flag consistency**: `relationship add/update` accept
  `--type`; `entity add --id` is optional when the props carry the schema
  primary key (conflicts fail naming both values).
- **`read_revision` on stats**: the stats surface carries the freshness
  counter as a first-class field; property-only updates provably advance
  it.
- **Compact JSON output**: `--json-compact` (or `CRUXIBLE_JSON_COMPACT=1`)
  emits single-line JSON through one central helper; pretty stays the
  default.

### Changed

- **CLI startup is ~8x faster on the read path**: lazy per-command
  loading (`--version`/`--help` ~60ms, previously ~500ms), and
  `cruxible_core.errors` no longer imports the HTTP client stack —
  exception identity across the core/client boundary is preserved via a
  shared dependency-free error base. Import-graph regression tests pin
  the win.

### Fixed

- **Kit bundles ship with every release**: the tag workflow deterministically
  rebuilds bundles, refuses digest drift from the committed manifest, and
  idempotently uploads them to the GitHub release. CI also checks every
  manifest URL once its version tag exists, preventing a published package
  from pointing all built-in kit aliases at missing release assets.

## 0.2.7 — 2026-07-20

### Added

- **Scoped daemon capability ceiling**: `cruxible server start
  --capability-ceiling <tier>` (or `CRUXIBLE_MODE`) fixes an immutable
  per-process permission ceiling using the existing tier hierarchy.
  Anonymous auth-off requests receive exactly the ceiling; bearer and
  relayed tiers are clamped to `min(token tier, ceiling)`, so a
  discovered admin token cannot exceed a lower ceiling. Config reload
  and in-place restart cannot alter it; refusals are typed (operation,
  required tier, ceiling) and identical across HTTP, CLI-against-daemon,
  and MCP; `/health` discloses the ceiling. Defaults unchanged when
  unset. Built for single-container agent deployments where the daemon
  boundary, not client curation, must carry enforcement.
- **Generic gate candidates**: gates of kind `generic` accept arbitrary
  caller-supplied candidate values from newline-delimited stdin or repeatable
  public `--candidate` arguments, enabling state-backed pre-action checks
  outside git. Empty input and terminal stdin fail closed; the hidden
  cross-kind `--value` diagnostic override is unchanged.

### Fixed

- **MCP union output schemas are object-rooted**: the four union-returning
  tools (`query`, `query_inline`, `list_queries`, `inspect_entity`) now
  publish `type: object` at the schema root alongside `anyOf`. Non-conformant
  roots made some MCP clients drop every tool on the server.
- **MCP tools/list no longer blocks on daemon reachability**: the advertised
  catalog is frozen from static metadata at server creation and server-mode
  tool calls run on worker threads, so listing answers immediately even when
  the daemon is down; individual calls fail per-tool with a clean error.
- **Dry-run validation parity**: invalid direct writes now raise the same
  `DataValidationError` in dry-run as in apply (previously dry-run buried
  validation errors in a success envelope with exit 0), across entity,
  relationship, and batch surfaces. Dry-run still mutates nothing and mints
  no receipt.

## 0.2.6 — 2026-07-18

### Added

- **Compact query catalog**: `query list` returns bounded summaries
  (name, mode, entry point, required params, result shape) instead of
  full definitions; `detail=full` preserves the previous payload and
  `query describe` stays the canonical detailed read.
- **Read output profiles**: a shared `compact`/`standard`/`full`
  serializer across query rows, inspect, get, sample, and list.
  `standard` is byte-identical to 0.2.5 and remains the HTTP default;
  MCP read tools default to compact identity cards that always preserve
  lifecycle and review markers (`CRUXIBLE_MCP_READ_PROFILE` overrides).
- **Bounded neighborhood inspection**: `entity inspect` gains multi-hop
  expansion with depth, direction, relationship/target-type filters,
  relationship-state visibility, property projection, and node/edge
  budgets with explicit truncation reasons. Expanded reads default to
  `state=all` per the inspection contract, and `edges_hidden_by_state`
  reports edges an explicit state filter suppressed.
- **Read revision and continuation**: a monotonic `read_revision`
  advances with every state-mutating commit (audit writes excluded) and
  rides every read envelope; list, catalog, and neighborhood reads
  accept opaque continuation tokens that fail with a typed 409 when
  state has moved; receipts pagination uses a keyset cursor. Silent
  truncation is gone: `sample` reports true totals, and empty pages
  with matches report `truncated`.
- **Graph layout for query output**: `layout=graph` returns each unique
  entity and relationship once with ordered result references and a
  compact path index; rows layout is unchanged and remains the default.
- **Agent-local working set (opt-in prototype)**: `--ws` or
  `CRUXIBLE_WORKING_SET=1` captures compact records of everything a
  JSON read returned into a grepable, credential-scoped JSONL cache;
  `cruxible ws path|status|verify|refresh|clear` manage it, `verify`
  checks freshness against the live revision and config digest, and the
  cache is never read by any write path. MCP capture is available via
  `CRUXIBLE_WORKING_SET_DIR` for co-located deployments.

### Changed

- Cold-start agent read cost on the in-repo read benchmark drops 86%
  end to end (methodology and raw results in `benchmarks/read_anchor/`).
- README restructured around a show-first fold; the full governed-domain
  walkthrough moved to `docs/deep-dive.md`.

## 0.2.5 — 2026-07-16

### Fixed

- **Tabular bundle loading tolerates optional columns**: JSON/JSONL
  reference bundles with columns that are null for the first hundred
  rows no longer crash canonical workflow ingest; schema inference now
  scans all rows.

### Changed

- MCP server instructions now document relationship truth-state
  semantics (live / accepted / pending / reviewable) so agents receive
  the review model without reading docs.

## 0.2.4 — 2026-07-16

Config composition lands: instances materialize from chains of config
layers (base kit → domain → overlay) instead of a single vendored file,
and every materialized config carries verifiable provenance.

### Added

- **Recursive N-ary config composition (`extends`)**: a config may extend
  multiple bases and bases may themselves extend, materialized with
  deterministic layering; ambiguous or conflicting layer identities in the
  chain are rejected rather than silently merged.
- **First-class default base kits**: a base kit role with an optional
  `requires_base` contract; `agent-operation` is the public init default,
  with an explicit `--bare` opt-out across CLI, MCP, HTTP, hosted runtime,
  and client surfaces. Base/domain/overlay ordering is validated and the
  composed base identity is reported.
- **Config provenance and `cruxible config status`**: every authored layer
  and its digest is recorded alongside the exact materialized bytes;
  generated active configs are stamped, source drift and hand-edits are
  detected (forged source manifests rejected), governed active configs are
  verified at daemon startup with an explicit recovery override, and
  provenance stays stable across kit repoints and checkout moves.
- **`judgment` proposal-policy preset** (agent-operation kit): planning
  judgments — e.g. work-item dependency edges — require maintainer
  rationale; source evidence is advisory rather than demanded.

### Changed

- **Overlay composition boundary preserved**: uploaded overlays keep their
  layer boundary through composition, so overlay edits cannot rewrite
  base-kit-owned config.

## 0.2.3 — 2026-07-12

Kit versions now track the release train: every bundled kit's manifest
version matches the release that ships it.

### Added

- **Frozen-property mutation guards (`type: frozen`)**: the guard grammar
  could only trigger on transitions *to* named values, so no property could
  be protected from *any* change. A frozen-property condition freezes the
  guarded property outright: updates that change it are refused while the
  entity's **stored, pre-write** state matches an optional `while`
  property=value clause — with no clause the property is immutable after
  create. Creates set the property freely and re-asserting the stored value
  is not a change. Because the clause reads before-state only, a single
  write that both leaves the freeze state and changes the frozen property
  (demote + retarget) is refused by design, and an update whose stored
  state cannot be read — or whose `while` clause value fails schema
  normalization — fails closed. Enforced at the shared guard
  chokepoint every entity write path runs through (`add_entity`,
  `batch_direct_write`, canonical workflow apply). Entity types only in
  v1 — config lint refuses freeze declarations on relationship types.
  Compact grammar: `freeze: <Entity>.<prop>` with an optional `while:`
  mapping. The agent-operation kit closes two holes with it:
  `ReviewRequest.change_head` is frozen while `status=approved` (an
  approved review's pin can no longer be retargeted to an unreviewed SHA
  under the merge-review gate) and `StateNote.kind` is immutable after
  create (a reviewer's rationale note can no longer be re-kinded to
  `scratchpad` to hide it from curated reads).
- **`gates` config view**: `cruxible config views --view gates` renders
  declared repo gates as a generated Markdown block (opt-in; not part of
  `--view all`). The agent-operation README now documents its
  `merge-review` gate with an authored Merge Gate section plus the
  generated block.

### Fixed

- **Kit catalog status is current**: `kits/README.md` now lists
  supply-chain-blast-radius and case-law-monitoring as `ready` — both ship
  working deterministic providers, pinned data, and worked demos, so the
  placeholder-provider caveat no longer applies.
- **kev-triage README no longer misstates the pipeline diagram**: the
  generated workflow-pipeline diagram is an inferred dependency ordering,
  not the onboarding order; the README says so and points at
  `docs/kev-guide.md` for the actual sequence.
- **kev-triage ships least-privilege MCP config**: `.mcp.json` now sets
  `CRUXIBLE_MODE=governed_write` instead of `admin`, with a README note
  that `group resolve` and initial canonical applies need a higher tier.

## 0.2.2 — 2026-07-12

### Added

- **`cruxible gate`: declared merge gates enforced from state**: a `gates:`
  config element declares named, kind-based gates — `{kind, entity_type,
  match_property, condition}`, where `kind` selects a source adapter that
  supplies the candidate values to check. `cruxible gate check <name>`
  evaluates a gate; the only v1 kind, `git-pre-push`, reads git's pre-push
  protocol and requires every parent of every pushed merge commit to be
  pinned by a matching entity in state, refusing the push otherwise (fail
  closed on any error). The agent-operation kit ships a `merge-review` gate
  (ReviewRequest / change_head / approved) so a repo can gate merges on
  approved reviews with a one-line pre-push hook. Doctrine: a *guard* blocks
  a write into state; a *gate* lets the world act only if state agrees.
- **Approval actor separation (`distinct_from_creation_actor`)**: mutation
  guards can now require that the acting actor differ from the actor that
  created the target entity — anchored on the creation receipt's
  server-derived actor identity, never on writable properties. Fail-closed:
  entities with no committed creation receipt or no recorded creation actor
  refuse the guarded transition, and create-with-guarded-value is always
  refused. The agent-operation kit's review-approval guard now combines its
  allow-list with separation, so the actor that files a ReviewRequest can
  no longer approve it. Consequence: importing records in an
  already-approved state is refused — land reviews as `requested` and
  approve under a second credential.

### Security

- **Feedback channel now honors write-tier boundaries**
  (wi-feedback-write-tier-bypass): a `governed_write` feedback `correct`
  could apply arbitrary edge property corrections to relationship types
  whose direct-write surface requires `graph_write`, and `reject`/`flag`
  could move an edge out of live review state with no actor identity under
  server auth. Corrections are now gated at the corrected relationship
  type's config-declared `write_tier` (default `graph_write`) across
  `feedback`, `feedback_batch` (strictest corrected type in a mixed batch),
  and `feedback_from_query` (target resolved from the receipt before the
  check), refusing with the same `PermissionDeniedError` as the direct-write
  facades. Under server auth, **every** feedback action (`approve` /
  `correct` / `reject` / `flag`) now requires a resolved actor identity —
  anonymous retraction ends alongside anonymous promotion. Auth-off local
  behavior is unchanged, as are governed corrections on types that declare
  `write_tier: governed_write`.

## 0.2.1 — 2026-07-11

### Added

- **Config-declared write tiers (`write_tier`)**: entity and relationship
  types may declare `write_tier: governed_write` to open their direct-write
  surface (`add_entity` / `add_relationship` / `batch_direct_write`) to
  `governed_write` actors. Undeclared types keep requiring `graph_write`;
  mixed payloads are gated at the strictest touched type; mutation guards
  and `write_policy` run unchanged after the tier check. Config lint
  rejects non-write tiers (`read_only`, `admin`) and tier declarations on
  `proposal_only`/`mint_only` types. See "Config-Declared Write Tiers"
  in the config reference.
- **agent-operation kit: scratchpad notes + Decision acceptance guard**:
  `state_note_kind` gains `scratchpad` — an implementer's mid-flight
  working state. StateNote and its attachment edges declare
  `write_tier: governed_write`, so implementer agents can write notes
  without `graph_write`. Curated note reads (`recent_state_notes`,
  `state_notes_for_work_item`, `state_notes_for_review_request`, and the
  bounded note sets of the context queries) exclude scratchpad notes; the
  new `work_item_scratchpad` query replays a work item's scratchpad notes
  in created order for mid-flight pickup. A new
  `decision_acceptance_requires_authorized_actor` mutation guard requires
  the `authorized-reviewer` actor to move a Decision to `accepted` —
  including create-with-accepted (proposed decisions stay writable at the
  normal tier). Trust boundary, on the record: the note surface (all
  kinds, creates and updates) is now governed_write territory — note
  content is governed_write-trust while verdicts and lifecycle stay
  actor-guarded; see the kit README's Note-Surface Trust Boundary.

### Fixed

- **Config reload refuses to strand stored graph records**: reloading a
  config that no longer declares entity or relationship types present in
  the stored graph used to succeed silently and break every read of
  those records. Reload now refuses before any write, listing the
  stranded types with counts; `--allow-orphans` proceeds explicitly and
  the response carries the stranding report. Every successful reload now
  reports its type delta, and a reload with a corrupted current config
  still works as the repair path (delta reported as unknown).
- **Snapshot clones are reachable on auth-enabled daemons**: cloning used
  to mint a new instance with no credentials at all — instance-scoped
  source credentials couldn't reach it and nothing could be claimed or
  recovered. The clone response now returns a one-time ADMIN credential
  for the new instance (same conventions as `credential claim-bootstrap`);
  auth-disabled daemons are unchanged.
- **Heterogeneous query returns are labeled correctly**: queries returning
  `AnyEntity` now project `entity_type` and `entity_id` for every row
  instead of mislabeling rows under the entry point's key, and composed
  configs that select keys from unresolved return types fail config lint
  instead of silently disabling the check.

## 0.2.0 — 2026-07-07

The first broadly usable release: hard state for AI agents — typed, governed,
receipted — with composable starter kits and a complete evidence loop.

### Added

- **Multi-kit compose at init**: `cruxible init --kit <base> --kit <overlay>`
  composes overlay kits over a base state in one instance under a unified
  `kits/<kit_id>/` layout; overlay resolution comes from kit manifests
  (`target_state`), with fail-closed namespacing and merged locks.
- **Evidence guard** (`require_evidence_on_support`): opt-in per signal
  source — a support signal carrying no evidence escalates to review and can
  never auto-resolve. All bundled kits opt in: every support verdict the
  shipped kits emit is evidence-backed by construction.
- **Source artifact loop, end to end**: caller-supplied deterministic ids on
  registration (`--id`, HTTP, MCP); a `register_source_artifacts` workflow
  step (canonical-only, content-is-data, idempotent re-runs); read routes for
  browsing registered documents and their chunks; CI-grade evidence
  discipline (quoted evidence locators are recomputed against pinned source
  texts on every test run).
- **Local admin recovery**: `cruxible credential recover-admin` ends the
  permanent-lockout failure when an admin token is lost — local-only, rooted
  in filesystem ownership, fully audited.
- **Case-law monitoring kit**: real Chevron-cluster corpus (11 public-domain
  opinion texts, digest-pinned, with verbatim-quote evidence locators),
  synthetic law firm, two-act bad-law demo, governed citator treatment edges.
- **Supply-chain blast-radius kit**: real VORON 2.4 BOM traced to pinned
  upstream artifacts, incident cascade with alternate-sourcing-aware
  verdicts, buffer-coverage arithmetic, differential product exposure.
- **LLM wiki import**: `scripts/import_markdown.py` plus a recipe
  (`docs/recipes/llm-wiki-to-instance.md`) — wiki pages register as pinned
  source artifacts, an agent proposes the typed state, every migrated claim
  keeps a citation into the page it came from.
- **Provider SDK**: blessed evidence-locator constructors, artifact JSON
  access, tri-state verdict vocabulary (`cruxible_core.provider.payloads`).
- Generated kit READMEs: provider contracts, schema catalog, overlay-scoped
  views, signal-policy catalog (including the evidence-guard column).
- State health: unevidenced-support counts scoped to guarded sources.
- `docs/state-resolution-and-maintenance.md`: how conflicts resolve, what
  each permission tier can touch, how state ages and gets repaired.

### Changed

- **The package is now `cruxible`** (was `cruxible-core`): `pip install
  cruxible`. The import remains `cruxible_core` for 0.2. Existing 0.1.x
  installs of `cruxible-core` are unaffected; a compatibility stub will
  follow.

- Utility workflow outputs pipe into strict contracts: core strips its own
  `source_metadata` envelope at workflow-input validation (undeclared extras
  are still refused).
- Providers never fetch: live acquisition moved out of kit providers into
  standalone scripts at the artifact seam; all bundled providers are pure
  functions over workflow data.
- Signal-policy config refuses unknown keys — a typo'd enforcement flag is a
  config error, not a silently disabled guard.
- `READ_ONLY` includes browsing registered source documents (list + full
  read), consistent with the existing dereference tier.

### Fixed

- Server-mode `relationship get` no longer drops trust metadata — approved,
  group-provenanced edges rendered as unreviewed/unattributed over HTTP.
- Seed evidence chunk pins recomputed with the artifact parser; drift is now
  a CI failure.

### Security

- Admin recovery reviewed adversarially (uid-rooted, lock-guarded, audited;
  recovery grants nothing filesystem ownership didn't already grant).
- Evidence guard reviewed adversarially, including fabricated-evidence
  attacks; workflow artifact registration is provably preview-safe (nothing
  persists before apply).
