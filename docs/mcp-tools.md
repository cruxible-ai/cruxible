# MCP tool reference

The MCP server (`cruxible mcp`) is a client of the daemon's HTTP API, the same
API the CLI and the Python SDK use; every tool runs on the daemon. Tool names
follow the CLI command path: `cruxible proposal approve` is
`cruxible_proposal_approve`. `cruxible_server_info` reports adapter and daemon
metadata.

The MCP server serves a single 20-tool agent surface covering the everyday
read, write, work-lease, proposal, inbox disposition, and identity loop:

- reads and attention: `cruxible_orient` (the map of accepted state, one kind
  in full, or one paged section), `cruxible_query` (any question as rows of
  values with verdict flags), `cruxible_sql` (bounded, CTE-safe read-only SQL
  `SELECT` over accepted logical views), `cruxible_get` (one thing by any
  reference; `detail` picks summary, evidence, why, history, incoming,
  dependents, pairs, runs, backlinks, notes, proof, or a Document body range),
  `cruxible_backlinks` (notes, section citations, and guidance pointing at a
  target), `cruxible_source_capture_landings` (chronological Capture landing
  history for one governed source), and `cruxible_next` (the ranked work queue);
- work-queue coordination leases: `cruxible_next_claim`, `cruxible_next_renew`,
  and `cruxible_next_release`;
- governed writes: `cruxible_write` (atomic `create`, `set`, `add`, `retire`,
  `rebind`, and `about` changes, Markdown `docs` operations, and `definitions`);
- proposals through activation: `cruxible_proposal_list`,
  `cruxible_proposal_review`, `cruxible_proposal_approve`,
  `cruxible_proposal_withdraw`, and `cruxible_proposal_activate`;
- inbox dispositions: `cruxible_inbox_ack` and `cruxible_inbox_dismiss`;
- identity and versions: `cruxible_whoami` and `cruxible_server_info`.

Specialized administration and authoring (`cruxible init`, `cruxible console`,
hosts, providers, kits, projection blocks, captures, file catalog commands,
vocabulary files, principals, compiler upgrades, Procedures, Lines, Runbooks,
predictions, Claim attestations, duplicates, audit, since, coverage, floor
export, inbox listing/reading/linking, proposal reject/readmit and external
split-signing, plus single-change `set`/`add`/`retire`/`link` shortcuts) stay
available through the [CLI](cli-reference.md) and the Python SDK.

The legacy `CRUXIBLE_MCP_PROFILE=full` split has been retired: setting
`CRUXIBLE_MCP_PROFILE=full` (or any value other than unset/`default`) is
refused at startup. `CRUXIBLE_MCP_TOOLS` (a comma-separated list of tool names
from the 20-tool catalog) narrows the advertised set further to exactly those
tools; unknown or retired names fail closed at startup. `CRUXIBLE_MODE`
(below) caps the server's permission tier, hiding tools above it and capping
every call at the daemon. There is no separate version tool: `cruxible_whoami`
and `cruxible_server_info` both report the MCP adapter's package version and
the daemon's (`GET /version`).

To find something by name, grep the floor (`.cruxible/floor/`, which
`cruxible floor export` writes or the daemon delivers) and call `cruxible_get`
on the ref a hit names; an agent without a shell searches values with
`cruxible_query` and `contains` or queries accepted views with `cruxible_sql`.

**Argument names.** Each tool's schema (from `tools/list`) names its
arguments, and some differ from the CLI flags. A tool refuses any argument its
schema does not declare (`cruxible.mcp.argument_unknown`) and lists the
arguments it takes, so a misspelled argument never runs with defaults:

~~~text
cruxible.mcp.argument_unknown: tool 'cruxible_get' takes no argument 'detials'; its arguments: instance_id, ref, detail, range, at, evaluation_time, limit, cursor, field
~~~

**Results.** `tools/list` advertises compact object schemas with the required
top-level fields and the warning variants for `cruxible_write`. The adapter
keeps the full result models for validation. Clients receive both structured
content and a text rendering.

## The daemon

Every tool runs on a Cruxible daemon; the MCP server is a client of it and never
serves state in its own process. It picks the daemon in this order:

1. `CRUXIBLE_SERVER_SOCKET` or `CRUXIBLE_SERVER_URL` in its own environment;
2. the transport the MCP workspace's `.cruxible/coverage.json` binds together
   with an instance;
3. the default socket, `~/.cruxible/run/daemon.sock` (under `CRUXIBLE_STATE_ROOT`
   when that is set), when a daemon answers there;
4. otherwise it starts one under that state root, holding
   `<state root>/run/autostart.lock` so two MCP servers never start two: a live
   daemon already serving the state root is reused, an installed user service
   (`cruxible server install-service`) is started, and with neither it runs
   `cruxible server start --socket <default socket>` detached, writing its
   output to `<state root>/run/daemon.out`. The daemon outlives the MCP server.

A transport from 1 or 2 that does not answer is refused by name; the server never
starts a daemon in its place, whichever socket a workspace binding names (the
default one included). When no daemon can be started, the call fails with
`cruxible.mcp.daemon_unavailable` naming the failed step and the repair: start
one with `cruxible server start`, install the service, or set a transport. A
started daemon inherits an allowlist of the MCP server's environment: process
basics (`PATH`, `HOME`, user, shell, temporary directories, locale, `TZ`, the XDG
directories, `VIRTUAL_ENV`, `PYTHONPATH`), proxy and certificate settings, uv's
cache and index URLs, `GIT_SSH_COMMAND`, and daemon configuration. Nothing else
reaches it: not the server's transport, tier, instance or principal, and no
credential (Cruxible tokens and keys, API keys, cloud or forge tokens).

The MCP server, the CLI and the SDK each ask the daemon's `/version` once per
process before their first real request. The same authoring contract snapshot
digest proceeds silently whatever the package versions. A different digest in
the same `major.minor` release series still serves reads and refuses each write
before sending it. A daemon in another release series, or one that reports no
digest, refuses every call. A refusal is
`cruxible.sdk.daemon_version_incompatible` in one line naming both versions,
both digests, where the daemon is and the fix (stop it with `cruxible server
stop` and rerun, or use the daemon's version). `cruxible --version`, `--help`,
`server stop` and `context show` never refuse. `CRUXIBLE_SKIP_VERSION_CHECK=1`
skips the check, for development only. `cruxible --version` prints the version,
the contract digest's first 12 hex and, in a source checkout, the commit.

The MCP server logs warnings and errors on stderr. `FASTMCP_LOG_LEVEL`
(`DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`) picks another level, and
`CRUXIBLE_DEBUG` turns on `INFO`, which logs each daemon request and tool
call.

## Instances and the adapter environment

**Loading a principal's `cruxible.env` without copying tokens.** Point the MCP
server at the file `cruxible init` or `cruxible principal add` wrote with
`--env-file DIR/cruxible.env` (on `cruxible mcp` or `cruxible-mcp`) or
`CRUXIBLE_ENV_FILE=DIR/cruxible.env` in the MCP client config's `env` block.
Only allowlisted `CRUXIBLE_*` variables are read; process environment variables
always take precedence; a file holding `CRUXIBLE_SERVER_BEARER_TOKEN` must be
owner-only (`0600`) and never a symlink. Keeping the bearer token inside the
`0600` file avoids pasting secrets into MCP client JSON.

Every tool that acts on one instance takes an optional `instance_id`. Omitted,
it defaults to `CRUXIBLE_INSTANCE_ID` in the MCP server's own environment (set it
in the `env` block of the MCP client config, or via `CRUXIBLE_ENV_FILE`), and then to the instance the MCP
workspace's `.cruxible/coverage.json` binds, provided the binding names the
server's daemon; a binding on another daemon than the environment's is refused.
The server never reads remembered CLI context. With none of these, the call fails and
names `CRUXIBLE_INSTANCE_ID`. `cruxible_whoami` returns the instance it resolved together
with the caller's identity there.

`CRUXIBLE_PRINCIPAL_ID` in the same `env` block names the principal the MCP
server acts as; it is sent with every request, and the daemon checks it is a
registered, active principal before any write it attributes to it (reads stay
open). With daemon auth off
it is a claim of identity, not authentication (`authenticated: false` in
`whoami`): every process of the same OS user is equally trusted. `whoami` also
reports `can_author` and, when false, the `authoring_refusal` (code, detail and
repair) that authoring would return.

**The folder's identity record.** On one machine the person and an agent started
in their project folder cannot be told apart, so `cruxible init` (and
`cruxible workspace attach`, when the CLI knows who acts) writes
`.cruxible/identity.json` beside the binding: the owner's principal ID, its
instance ID and the absolute path of its key directory, which stays outside the
project. It never holds a key or a token; committed by accident it reveals a
principal ID, an instance ID and one local path (it is in Git's `info/exclude`
like the binding). With none of `CRUXIBLE_PRINCIPAL_ID`, `CRUXIBLE_PRINCIPAL_KEY`,
`CRUXIBLE_MCP_KEY_DIR` or a bearer token in its environment, the MCP server
started in that folder acts as that principal for attributed writes and
`cruxible_proposal_approve`, and the CLI there does
the same when its remembered context names no principal for the instance. Any
of those variables takes precedence, so each agent session of a team can still
be its own principal. The record is read only at the workspace root the shared
resolver chooses and only over a local daemon socket; a TCP daemon ignores it.
Before acting on it the server checks the principal is active on the instance and
the key in that directory is its registered key; otherwise it refuses with
`cruxible.identity.folder_record_invalid`, `folder_key_unavailable`,
`folder_key_mismatch` or `folder_principal_unknown` and the repair, never falling
back to `operator`. The repair fits the case: restore a missing or exposed key at
the recorded path (mode 0600, in a 0700 directory); for a key or principal the
instance does not hold, record the right principal by attaching with it and its
key (`CRUXIBLE_PRINCIPAL_ID=ID CRUXIBLE_PRINCIPAL_KEY=/abs/keys/ID.ed25519 cruxible
workspace attach --replace`) or remove the record;
for a record that is not this folder's, remove it or record it again. The
environment variables above override the record in every case. `whoami`'s `identity_source` says which applied:
`environment`, `folder` or `none`.

So an MCP server started in an initialized project acts as its owner by
default. A reviewer's server is a second server whose `env` block sets
`CRUXIBLE_PRINCIPAL_ID=reviewer` (or `CRUXIBLE_ENV_FILE=/path/to/reviewer/cruxible.env`);
nothing else is needed on the machine where `cruxible init
--require-independent-approval` or `cruxible principal add` made the reviewer,
because its key is found from its remembered settings (init keeps it in
`$XDG_CONFIG_HOME/cruxible/keys/INSTANCE/reviewer`, by default
`~/.config/cruxible/keys/INSTANCE/reviewer`, or the `--reviewer-key-dir DIR`
given). Cosign between agents on one machine is a convention, not a
security boundary: any process of the OS user can read both keys.

`CRUXIBLE_MCP_WORKSPACE_ROOT` selects the client-owned workspace for tools that
read or write local files (such as `cruxible_write` file/section citations and
`docs`, `cruxible_backlinks` drift checks, and `cruxible_next` workspace
observations). The stdio MCP process is the client-side adapter; the workspace
defaults to its working directory (or MCP client roots when the host supplies
them). All tool paths are normalized relative paths confined under that root;
the daemon receives bytes and typed observations, never a client filesystem
path. `cruxible_proposal_activate` is a daemon act and writes nothing locally:
the daemon's floor-refresh trigger delivers the floor to a workspace it serves,
and `cruxible floor export` pulls it elsewhere.

`CRUXIBLE_MCP_KEY_DIR` names the directory of local approval keys that
`cruxible_proposal_approve` signs with: an absolute path outside the workspace
holding `<signer_id>.ed25519`, the layout `cruxible principal add
--key-dir` and `cruxible init --key-dir` write. Set it in the MCP
server's environment; no tool argument can name a key path. The tool signs as
`signer_id`, else as the principal the server acts as, else as the directory's
only key. A server started with a principal's `cruxible.env`
(`CRUXIBLE_ENV_FILE`, `--env-file`, or `CRUXIBLE_PRINCIPAL_ID` and
`CRUXIBLE_PRINCIPAL_KEY`) needs no key directory:
the key is found by the lookup the CLI and the SDK use (see `principal add` in
the [CLI reference](cli-reference.md)), never another principal's. The order
is: `<signer>.ed25519` in `CRUXIBLE_MCP_KEY_DIR`; `CRUXIBLE_PRINCIPAL_KEY`
(never when `CRUXIBLE_PRINCIPAL_ID` names another principal); the settings
remembered for that principal on this instance; the folder identity record,
if it names that principal; the default key directory `cruxible init` uses.

Passing the reviewed `candidate_digest` binds the approval to that candidate:
if accepted state moved and the daemon proposed the change again at the head,
the tool refuses `cruxible.approval.reviewed_candidate_changed`, naming the
new proposal and whether its members are identical, and signs nothing; review
that proposal and approve it. Without `candidate_digest`, a proposal proposed
again at the head with identical members is signed in the same call (the
receipt names the replaced proposal in `readmits`). The replaced proposal
reads `settled` with `terminal_reason: superseded`, `superseded_by` and
`closed_by` in `cruxible_proposal_list` and `cruxible_get`. A rejected or
withdrawn proposal carries `closed_by`, `closed_at` and `closed_reason` (the
reviewer's or author's reason, whole) in the same two reads, so its author can
read why. `cruxible_get` takes a proposal id with or without `sha256:`, whole
or as a unique prefix of at least 8 hex characters.

~~~text
cruxible.approval.reviewed_candidate_changed: proposal sha256:5ed08a4a… was proposed again at the head as sha256:04bf2c9f… (candidate sha256:391b803f…), not the reviewed sha256:612bcb60…; members identical: true; nothing was signed. Review sha256:04bf2c9f… and approve it Repair: cruxible_proposal_review(proposal_id="sha256:04bf2c9f…")
~~~

Initializing a project folder (`cruxible init`, or `cruxible init
--require-independent-approval` to create owner and reviewer together) and
adding principals (`cruxible principal add`) are CLI operations. When using
`CRUXIBLE_MCP_KEY_DIR`, set `CRUXIBLE_PRINCIPAL_ID` beside it: the key
directory makes the environment the identity source, so with no principal ID
the server's requests name no principal, and governed acts refuse
`cruxible.identity.principal_unconfigured`. Only the public attestation leaves
the process; key bytes never appear in a result or a log line.

## Skills

The server also serves agent skills through the MCP Skills extension
([SEP-2640](https://github.com/modelcontextprotocol/ext-skills),
`io.modelcontextprotocol/skills`), for hosts that implement it. `initialize`
declares the extension under `capabilities.extensions` beside `resources`, as
an empty object (`resources/directory/read` is not implemented, so
`directoryRead` is not declared). Two methods answer:

- `skills/list` returns one entry per skill: the URI of its `SKILL.md`, its
  frontmatter verbatim, and a complete manifest of its files, each with its
  URI, `sha256:` digest and byte size. There is no paging (`nextCursor` is
  never set); `ttlMs` is 60000 and `cacheScope` is `public` for the built-in
  skills alone, `private` once a kit skill is listed.
- `skills/get` with `params.uri` (a `SKILL.md` URI) returns that one entry; a
  URI that is no served skill refuses with `-32602`.

Every file is a resource read with the standard `resources/read` (and listed
by `resources/list`; a `SKILL.md` carries the skill's name and description):

| Skills | URI | Source |
|---|---|---|
| The five built-in skills (`survey`, `create-state`, `automate-state`, `adopt-kit`, `review-state`) | `skill://<name>/<file>` | The installed `cruxible` package, the same files `cruxible skills install` copies |
| Each installed kit's agent skills | `skill://kits/<kit>/<name>/<file>` | The client's verified kit cache (`kit add --commit`, `kit pull`) |

Kit skills are listed only when a daemon already answers (configured, or the
default socket) and an instance is configured: listing never starts a daemon.
A kit whose cached copy is missing or damaged, or a kit skill whose `SKILL.md`
has no valid frontmatter, is left out alone; the built-in skills always serve.
Reading a skill grants nothing: the skills are instructions for the agent,
and every operation they name still runs through the tools and tiers below.

## Which daemon operations each tool publishes

The served-surface snapshot under `tests/goldens/playbill/` is the
machine-readable inventory of the whole served surface. Its `surface.mcp_tools` rows carry
`client_operations`: the daemon client operations each tool reaches, per tool.
MCP reaches state only through the daemon, so each operation is an HTTP route,
and that route's row in `surface.http_routes` names the facade verbs it reaches.
A deployment that decides what may be reached over MCP reads this join, or
enforces at the daemon's routes, rather than inferring it from the
`cruxible_<verb>` / `handle_<verb>` spelling, which nothing guarantees.

The list is a reachability closure, not a read of the handler's own body: it
covers the operations the handler calls itself, those of a sibling helper it
delegates to, and those of the shared client-side code it hands the client to
(workspace observation and write evidence). An empty list means the tool
reaches no daemon operation at all. A mutating tool may not publish an empty
list without a declared exception naming its reason
(`tests/test_guardrails/test_playbill_v1_served_surface.py`), because an
overlay reading `[]` as "reaches nothing" would fail open.

Every row is covered by the snapshot's `succession.surface_digest`, so a tool
that starts reaching one more operation moves the pin.

## Runtime and identity

Setting up a host (`cruxible init` or `cruxible host create`), opening the
console (`cruxible console`), managing credentials, principals, providers,
kits, projection blocks, file catalogs, vocabulary files, Procedures, Lines,
Runbooks, predictions, and stopping the daemon (`cruxible server stop`) are
CLI and SDK operations with no MCP tool.

| Tool | Purpose | Permission |
|---|---|---|
| `cruxible_server_info` | Return the adapter and daemon versions with daemon metadata; an instance-scoped credential gets its own instance's host and identity instead of a refusal | `READ_ONLY` |
| `cruxible_whoami` | Name the resolved instance, the credential-derived actor's identity and registration there, whether it can author (and the repair when not), the server's `mode_cap` and `effective_permission_mode`, and the adapter and daemon versions | `READ_ONLY` |

## Reads and attention

Accepted state is read through `cruxible_orient`, `cruxible_query`,
`cruxible_sql`, `cruxible_get`, `cruxible_backlinks`, and `cruxible_next`.
Documents are listed by `cruxible_orient(section="documents")` and read by
`cruxible_get(ref="Document:<name>")`, including `why`, `history` and `body`
details; a body read needs `GOVERNED_WRITE` and names the whole body's
`body_digest`.

`cruxible_query` takes one mode: compact (`kind` -- a Subject kind or a
definition kind: `ClaimType`, `Procedure`, `Trigger`, `Line`, `SubjectKind`,
`CaptureContract`, `ProcedureMandate`, `QueryDefinition` -- and/or free text
`contains`) or a named query `name` with `params` (`budgets`, `receipt`).
Inline `QueryDefinitionSpec` queries stay available through the CLI and Python
SDK. Each `where` filter is `{field, <operator>: value}` with one of `eq`,
`ne`, `lt`, `lte`, `gt`, `gte`, `in` (a list), `exists` (a boolean) or
`contains` (case-insensitive text); filters combine as all-of. Rows lead with
values and carry `flags` (`stale`, `contested`, `contradicted`, `uncovered`,
`unsure_hold`). Lists that outgrow one answer are paged with `limit` and
`cursor`; a stale cursor refuses `cruxible.list.cursor_stale`.

| Tool | Purpose | Permission |
|---|---|---|
| `cruxible_orient` | Map accepted state in one call, as a small index: Subject kinds with live counts, identity rules and field names, artifact counts, named queries, `you`, `attention`, and runnable next calls; `kind` reads one kind in full with sample Subject IDs, and `section` pages one family (`documents`, `procedures`, `claim_types`, `subject_kinds`, `queries`, `capabilities`, `operations`, `contracts`, `principals`, `policies`, `generations`, `graph`, `pins`, `activity`, `sources`, `runs`, `running`, `lines`, `runbooks`, `captures`, `capture_contracts`, `predictions`, `mandates`) | `READ_ONLY` |
| `cruxible_query` | Answer any question over accepted state in one call: compact (`kind` -- a Subject kind or definition kind -- and/or `contains`, with typed `where` filters, `select`, one-hop `follow`, `order_by`, `status`, `claims`) or a named query `name` with `params` (`budgets`, `receipt`); rows of values with `flags`, paged by `limit` and `cursor` | `READ_ONLY` |
| `cruxible_sql` | Run one bounded, CTE-safe read-only SQL `SELECT` (or `WITH ... SELECT`) over accepted logical views (`sql`, `params`, `limit`, `at`, `timeout_ms`) with C14 restricted-citation redaction under `READ_ONLY` | `READ_ONLY` |
| `cruxible_get` | Read one thing by any reference (Claim id or prefix, `kind/id` or `Subject:kind/id`, predicate, `ClaimType:`/`Document:`/`Procedure:`/`Capability:NAME@N`/`Contract:NAME@N`/`query:`/`CaptureContract:`/`Trigger:`/`Principal:`/`Provider:NAME[/BUILD]`, `ApprovalPolicy:instance`, `ProcedureRuntimePolicy:instance`, artifact path, proposal id or 8+ hex prefix, `NOTE-...`, or operational ref `ProcedureRun:RUN-...`, `Line:<name>`, `CAP-<12+ hex>`/`Capture:<digest>`, `ResolutionContract:<name>`, `Mandate:<name>`); `detail` selects `summary`, `evidence`, `why`, `history`, `incoming`, `dependents`, `pairs`, `runs`, `backlinks`, `notes`, `proof`, `proof_full`/`proof-full`, or `body` (with byte `range`); a wrong name refuses with the nearest names | `READ_ONLY` |
| `cruxible_backlinks` | Read what points into one target: `ref` a Subject (`kind/id`) for the notes and Documents linked `about` it and the workspace sections its live Claims cite; a ClaimType or Procedure for the Documents linked `guides` it; `file` alone or with `section` for the live Claims resting on that file/source or section; keyset-paged (`limit`, `cursor`) with workspace `drift` checks | `READ_ONLY` |
| `cruxible_source_capture_landings` | List chronological Capture landing history for one governed `source_id` (`limit`, `cursor`), newest first, respecting C14 withholding fail-closed | `READ_ONLY` |
| `cruxible_next` | Rank outstanding repair work, conflicts, and stale evidence with the exact next operation for each row; pass optional `ref` (a Subject `kind/id` or live/retired Claim `CLM-...`/`kind/id#field`) to filter the grouped queue to rows whose subject or related identities (or any grouped finding) name that Claim, Subject, or any live/retired Claim of that Subject, plus `subject_kind_undeclared` rows matching the target Subject's kind, scanning its live Claims' cited files and every file holding registered projection blocks (in 0.8.4, narrowed `cruxible_next` does not list open proposals that would change the target, and an unregistered block in an unrelated file appears only in full `cruxible_next`); observes the MCP workspace's floor and declared sources as `cruxible next` does (`include_claimed` shows items held by active work leases) | `READ_ONLY` |
| `cruxible_next_claim` | Reserve one `next` work item for the calling principal under a server-time TTL (`item_id`, optional `ttl_seconds`) | `GOVERNED_WRITE` |
| `cruxible_next_renew` | Extend an active `next` work lease held by the calling principal (`item_id`, optional `ttl_seconds`, `lease_token`) | `GOVERNED_WRITE` |
| `cruxible_next_release` | Release an active `next` work lease (`item_id`, optional `lease_token`, `force=true` requires `ADMIN`) | `GOVERNED_WRITE` |

A row or nested finding in `cruxible_next` whose repair cannot run on this MCP
session (because its operation has no MCP tool, is excluded by
`CRUXIBLE_MCP_TOOLS`, requires a higher tier, or the caller cannot author)
stays in the queue with `repair: null` and `repair_requires` naming what
running it needs, so `orient` attention and the queue count it for every
caller.

## Writes

All MCP value writes (`create`, `set`, `add`, `retire`, `rebind`, `about`),
Markdown section edits (`docs`), and governed `definitions` submit through
`cruxible_write` as one atomic change set that admits or refuses whole. A
proposal is not accepted state; a Claim's verdict is computed at read time from
accepted law evidence.

`based_on` records what a judgment rests on by pinning each named live Claim
(`CLM-...`, `kind/id#field`, or `label#field` for a created Subject) at its
exact version as a `based-on` pin.

| Tool | Purpose | Permission |
|---|---|---|
| `cruxible_write` | Apply value changes (`create`, `set`, `add`, `retire`, `rebind`, `about`), Markdown section `docs` (`append`, `replace`), and/or `definitions` (`subject_kind`, `claim_type`, `claim_type_succession`, `contract`, `capability`, `capture_contract`, `procedure`, `procedure_mandate`, `line`, `trigger`, `runbook`, `query_definition`, `source`, `approval_policy`, `procedure_runtime_policy`, `subject`, `subject_succession`, `claim`, `claim_retirement`) as one atomic change set, accepted when policy and tier allow (`accept: never` keeps the proposal, `dry_run: true` validates without committing); cites workspace files, sections, snapshots, Captures, or contracts | `GOVERNED_WRITE` |

## Proposals

| Tool | Purpose | Permission |
|---|---|---|
| `cruxible_proposal_list` | List one page of open and terminal proposal evidence (`status`, `limit`, `cursor`) | `READ_ONLY` |
| `cruxible_proposal_review` | A proposal as a reviewer reads it: value changes with citations, definitions, blast radius, and paging (`changes_from`, `changes_limit`, `definitions_from`, `groups`, `include_changes`, `include_blast_radius`, `detail`, `evidence_only`, `item_reasons_after`, `item_reasons_limit`) | `READ_ONLY` |
| `cruxible_proposal_approve` | Challenge, sign with the signer's local key (`CRUXIBLE_PRINCIPAL_KEY`, `CRUXIBLE_MCP_KEY_DIR`, remembered settings, or folder record), and submit in one call; pass reviewed `candidate_digest` to bind to what you read; activates a candidate it completes unless `hold=true` | `GRAPH_WRITE` |
| `cruxible_proposal_withdraw` | Retire an open proposal that will never activate, with a recorded `reason` and optional `reason_code` | `GOVERNED_WRITE` |
| `cruxible_proposal_activate` | Activate an admitted candidate by compare-and-set once required approvals are in; returns the activation receipt (the daemon delivers the floor) | `GRAPH_WRITE` |

MCP never accepts a private key as a tool argument. `cruxible_proposal_approve`
signs client-side, in the MCP server process, with a key its environment or
remembered settings name; an external signer uses the CLI (`cruxible proposal
approve-prepare` / `approve-submit`) or the Python SDK. Only the public
attestation reaches the daemon.

Approve and activate on a proposal whose base moved behave as `cruxible
proposal approve` and `activate` do ([proposal](cli-reference.md#proposal)):
activation refuses `cruxible.approval.requirement_unsatisfied` until the
approvals are in; stale authoring/write and Procedure proposals recompile on
approve or activate; an already-accepted proposal refuses
`cruxible.proposal.already_accepted`.

## Inbox dispositions

Listing and reading Line inbox items (`cruxible inbox list`, `cruxible inbox
get`) and linking items (`cruxible inbox link`) stay on the CLI and Python SDK.
MCP exposes the two disposition tools used to clear reviewed items:

| Tool | Purpose | Permission |
|---|---|---|
| `cruxible_inbox_ack` | Acknowledge an inbox item: seen, owed nothing further | `GOVERNED_WRITE` |
| `cruxible_inbox_dismiss` | Dismiss an inbox item with a recorded `reason` | `GOVERNED_WRITE` |

## Permission tiers

Read operations require `read_only`. Governed write, proposal withdrawal, and
inbox disposition tools require `governed_write`. Approval submission and
activation require `graph_write`. Administration operations (principal changes,
compiler upgrades, provider installs, host init) require `admin` on the CLI or
Python SDK.

`CRUXIBLE_MODE` (`read_only`, `governed_write`, `graph_write`, or `admin`, the
default) fixes the MCP server's own tier: tools above it are not advertised,
and every call is capped at it. The cap is enforced by the daemon: below
`admin` the server sends it with every request as a ceiling, and the daemon
serves the request at the lower of that ceiling and the request's own
authority, so under a cap below `graph_write` a `cruxible_write` stays a
proposal it cannot activate. A call to a tool above the cap refuses
`cruxible.mcp.mode_insufficient`, naming the tier it needs and the repair
(raise `CRUXIBLE_MODE` and restart the server, or ask someone whose server
serves it). `cruxible_whoami` reports `mode_cap` and
`effective_permission_mode` (the lower of the credential's tier and the cap);
below `governed_write` it says the session cannot author
(`cruxible.identity.permission_insufficient`, repair: raise `CRUXIBLE_MODE`).

The daemon capability ceiling and bearer credential tier both apply. A
Cruxible principal signature is an additional governance condition, not a
replacement for transport authorization.
