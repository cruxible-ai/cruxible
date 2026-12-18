# Operating Cruxible as an AI agent

Cruxible is built so an agent's first reads are cheap and exact: a map, then
what needs attention, then values with their flags, and one thing in depth
only when the task needs it. Writes are governed: everything an agent changes
is checked, and the instance's approval policy decides what is accepted.

This page is the operating manual: how to connect, the loop to run, and the
rules to keep. Each step links to the guide that covers it in full. The
examples use the car parts example from
[Concepts](concepts.md#knowledge-as-claims).

## Connect

Pick the surface by what the agent can run:

1. **Primary path: CLI + typed Python SDK + Workspace Floor.** Whenever the
   agent has a shell and Python environment, use these three together:
   - **CLI** for fast reads, reverse citations, governed sources, and review
     (`cruxible orient`, `cruxible next`, `cruxible query`, `cruxible get`,
     `cruxible backlinks`, `cruxible source`, `cruxible proposal review`,
     `cruxible proposal approve`).
   - **Typed Python SDK** as the primary authoring surface: `cruxible init`
     and floor delivery keep `.cruxible/schema.py` current (or run
     `cruxible stub --out .cruxible/schema.py`; bare `cruxible stub` prints to
     stdout) so the instance's kinds, fields and enum members are checked in
     the editor or pyright, not at the daemon; `Cruxible.connect()`, plain
     `Subject` models, `cx.tx(...)`, and `cite(...)` accept Python values
     instead of raw JSON shapes. `cruxible python script.py` (or
     `-c CODE`, or `- <<'PY'`) runs with the CLI's own interpreter and
     connection, from any repository, whatever its language or virtual
     environment. See [Writing from the SDK](#writing-from-the-sdk).
   - **Workspace Floor** (`.cruxible/floor/current/<kind>/INDEX`,
     `.cruxible/floor/changes/INDEX`, and a `< 1 KB` `manifest.json` with
     per-file hashes split into `checksums.json`) for instant local grep and
     recent-change orientation.
2. **Optional / secondary: MCP, for MCP-only clients.** Use `cruxible mcp` when
   the host has no shell or code environment. MCP read and write payloads are
   compacted to keep context overhead low.

**MCP (optional).** An MCP-only client launches `cruxible mcp` (`uvx cruxible
mcp` from the registry listing). Every tool runs on a daemon; the server is
only its client.

~~~json
{
  "mcpServers": {
    "cruxible": {
      "command": "uvx",
      "args": ["cruxible", "mcp"],
      "env": {
        "CRUXIBLE_SERVER_SOCKET": "/path/to/.cruxible/run/daemon.sock",
        "CRUXIBLE_INSTANCE_ID": "inst_…",
        "CRUXIBLE_PRINCIPAL_ID": "agent-b"
      }
    }
  }
}
~~~

**Environment and defaults** (see [MCP tools](mcp-tools.md) for every variable):

- **Daemon**: without a socket or URL, `cruxible mcp` reuses the local daemon on
  `~/.cruxible/run/daemon.sock`, starting one when none answers.
- **Instance**: without `CRUXIBLE_INSTANCE_ID`, it uses the instance bound in
  the workspace's `.cruxible/coverage.json`.
- **Identity and auth**: `CRUXIBLE_PRINCIPAL_ID` names the principal the agent
  acts as; on a daemon with auth, `CRUXIBLE_SERVER_BEARER_TOKEN` carries its
  credential. `cruxible principal add NAME --key-dir DIR` writes all of these
  settings to `DIR/cruxible.env` (`0600`). Pass `--env-file DIR/cruxible.env`
  (or set `CRUXIBLE_ENV_FILE=DIR/cruxible.env` in the MCP `env` block) to load
  it directly without copying tokens into client JSON.

**Initialization and cosign.** Setup (starting a daemon, `cruxible init`,
adding principals) is operator work on the CLI (not part of the 16-tool MCP
surface).

- **New instance with cosign**: run `cruxible init
  --require-independent-approval`. It creates the reviewer's key and settings
  beside the owner's (`$XDG_CONFIG_HOME/cruxible/keys/INSTANCE/reviewer`, by
  default `~/.config/cruxible/keys/INSTANCE/reviewer`; `--reviewer-key-dir DIR`
  puts them elsewhere). On an already-initialized instance, `init` answers
  "already initialized" and adds nothing.
- **Adding cosign to an existing instance**: run these two CLI steps in order: add
  the reviewer first, because once `independent_approval_required` lands, the
  owner can no longer land a change alone (`graph_write` is the tier that may
  submit approvals when the daemon runs with auth):

~~~bash
cruxible principal add reviewer --key-dir DIR --signer-key OWNER_KEY --mode graph_write
cruxible write policy.json
~~~

Some operator acts have no MCP tool, so an agent asks for them or runs them
as CLI steps: making a principal's key (`cruxible principal add NAME --key-dir
DIR`, and `cruxible init` for the owner's and the reviewer's), managing
governed sources (`cruxible source add PATH [PATH ...]`, `cruxible source
ingest PATH`, `cruxible source export|plan|apply`), and stopping the daemon
(`cruxible server stop`).

First setup on one machine, in order:

1. In the project folder, run `cruxible init --principal-id owner
   --require-independent-approval`. This is the recommended setup, cosign: an
   owner who writes and a reviewer who approves. Init prints how to act as the
   reviewer (`cruxible context use --principal reviewer`, or
   `CRUXIBLE_ENV_FILE` naming its settings for another process).
   With no daemon running, the CLI starts one on
   `~/.cruxible/run/daemon.sock` and says so (`cruxible server stop` stops
   it). The folder may be a Git repository or not; init writes
   `.cruxible/coverage.json` there, which gives CLI and MCP the daemon and
   instance. A plain `cruxible init --principal-id owner` is the one-owner
   option: no reviewer, and every write lands at once.
2. Approve the base kit as the reviewer; under cosign it waits like any other
   change. Init prints the command (`cruxible proposal approve ID --signer-id
   reviewer`).
3. A refusal that says a command "needs server mode" means no daemon was found
   and none could be started (`--no-autostart`, for example): start one with
   `cruxible server start --socket ~/.cruxible/run/daemon.sock`, or pass
   `--server-socket PATH`.
4. In a Git repository the daemon also mirrors the ledger into it (the
   `cruxible-ledger` remote that `proposal review --detail` diffs against). A
   plain folder has no mirror; after `git init` there, `cruxible workspace
   attach` turns it on.
5. An agent started in the project acts as its owner with no configuration:
   init's `.cruxible/identity.json` names the owner (see
   [MCP tools](mcp-tools.md#instances-and-the-adapter-environment)). A
   reviewing session is its own MCP server or shell with
   `CRUXIBLE_PRINCIPAL_ID=reviewer` in its environment (`cruxible context use
   --principal reviewer` on the CLI). The key that signs as a principal is
   found in one order on CLI, SDK and MCP: an explicit key
   (`CRUXIBLE_PRINCIPAL_KEY`, the CLI's `--key`), then the settings remembered
   for that principal on this instance, then the folder identity if it names
   that principal, then the default key directory `cruxible init` uses;
   otherwise the call refuses and names the repair, and never signs with
   another principal's key. Add more principals with `cruxible
   principal add NAME --key-dir DIR`.

Cosign between agents on one machine is a convention, not a security boundary:
any process of the OS user can read both keys ([Review and
governance](review-and-governance.md#what-approval-protects-and-what-it-doesnt)).

Install the five general Cruxible skills into Claude Code, Codex, Cursor,
OpenCode, or any other Agent Skills host with:

~~~bash
npx skills add cruxible-ai/cruxible
# Optional domain kit skills (security-audit, project-state):
npx skills add cruxible-ai/cruxible-kits
~~~

The same five skills ship inside the `cruxible` wheel, so an installed CLI can
copy them with no Node and no network, always at the CLI's own version:

~~~bash
cruxible skills list
cruxible skills install                 # .agents/skills/ (cross-agent default)
cruxible skills install --claude        # .claude/skills/ (Claude Code)
cruxible skills install --dir DIR survey review-state
~~~

A folder that already holds the same files is left unchanged; one with other
content (an older release, a local edit) is skipped unless `--force` replaces
it whole. The MCP server also serves these skills, and any installed kit's
skills, to hosts that implement the MCP Skills extension (see
[MCP tools](mcp-tools.md#skills)).

The 23 user Markdown guides plus the Python SDK reference (`python-sdk.md`)
ship as plain Markdown files inside the installed `cruxible` package. Both
`cruxible orient` and `cruxible skills install` print the docs directory and
resolved Python SDK doc path (`Docs: <path>`, `SDK doc: <path>`) so agents can
search them offline with `rg` or `grep` and read only the matching lines
instead of dumping whole documents into context.

`survey` assesses a project with no instance or kit yet, `adopt-kit` starts
from a kit, and `create-state`, `automate-state` and `review-state` cover the
work after that. Optional Claude Code and Codex plugin bundles (which package
the same five skills with `uvx cruxible mcp`) also live in `plugins/README.md`.

The MCP server exposes a single 16-tool surface for the everyday agent loop:
`orient`, `query`, `sql`, `get`, `backlinks`, `next`, `write`,
`proposal_list`, `proposal_review`, `proposal_approve`, `proposal_withdraw`,
`proposal_activate`, `inbox_ack`, `inbox_dismiss`, `whoami` and `server_info`
(each prefixed `cruxible_`), with compact read and write payloads so MCP-only
clients stay within tight token budgets. Specialized administration and
authoring (init, providers, kits, blocks, captures, vocabulary files,
Procedures, Lines, Runbooks, predictions and principals) stay on the CLI and
Python SDK. `CRUXIBLE_MCP_TOOLS` narrows the advertised set further, and
`CRUXIBLE_MODE` and the credential's tier still gate every call.

**CLI.** Primary shell interface, with `--json` for structured output and
`--full-ids` when full 32-hex Claim IDs are needed (default output prints
human-readable `kind/id#field` refs and 12-hex `CLM-` short handles). After
`cruxible init` or `cruxible context use`, commands need no flags.

**Python.** `cruxible-client` is the typed SDK (`cruxible stub --out
.cruxible/schema.py` writes the workspace stub for editors, and `cruxible python
--check script.py` checks against the runner's cached per-instance stub):

~~~python
from cruxible_client import Cruxible

cx = Cruxible.connect()          # remembered context, or connect(target=..., instance=...)
print(cx.orient())               # the coordinate and the vocabulary
~~~

## A propose-only agent

A propose-only agent writes and proposes but can't approve or accept, so
everything it changes waits for a person. That limit is a credential tier
(`governed_write`), so it needs a daemon with auth. Start one with its own
state root:

~~~bash
cruxible server start --auth --state-root ~/.cruxible-team \
  --socket ~/.cruxible-team/run/daemon.sock
~~~

The daemon never prints its bootstrap secret; it writes it owner-only to
`<state-root>/daemon/bootstrap-secret`. In another shell, in a new repository,
allocate a host with the secret, claim the host's one-time admin credential,
and initialize with it:

~~~bash
mkdir team && cd team && git init
export CRUXIBLE_SERVER_SOCKET=~/.cruxible-team/run/daemon.sock
SECRET_FILE=~/.cruxible-team/daemon/bootstrap-secret
CRUXIBLE_SERVER_BEARER_TOKEN="$(cat "$SECRET_FILE")" cruxible host create
cruxible credential claim-bootstrap --secret-file "$SECRET_FILE"
CRUXIBLE_SERVER_BEARER_TOKEN=<the admin token it printed> cruxible init
~~~

`init` makes you the owner and mints your own credential into your settings,
which the CLI and the SDK remember. Add the agent in one command, which
registers its key and writes its `governed_write` credential into its own
settings file:

~~~bash
cruxible principal add agent-b --key-dir ~/agents/agent-b
~~~

Hand the agent `~/agents/agent-b/cruxible.env`: a shell or an MCP server loads
it (`set -a; . ~/agents/agent-b/cruxible.env; set +a`), and on this machine
`cruxible context use --principal agent-b` switches the CLI to it. Its writes
wait, and its approvals are refused:

~~~text
$ cruxible set catalog.part/bp-1142 title "Front brake pads" --because "Acme catalog 2026."
awaiting approval (generation 2, 4de2da8e1fc9)
  set catalog.part/bp-1142 title: Front brake pads  [CLM-…; verdict supported]
...
$ cruxible proposal approve sha256:33bafcbb… --yes
Error: cruxible proposal approve needs the graph_write tier; this credential is governed_write. …
~~~

You review and approve what it proposes under your own settings (`cruxible
context use --principal YOUR_ID`). With auth off, the same `principal add`
registers the agent and writes its settings without a credential, but every
process of your OS user is equally trusted, so the principal ID is a claim,
not a boundary. [Review and governance](review-and-governance.md) covers
tiers and approval policy.

## The loop

### 1. Orient

`orient` maps the instance in one call, as a small index: each kind with its
Subject count and field names, who you are, what needs attention, and the next
calls to make.

~~~text
$ cruxible orient
Cruxible inst_12acc3474754447c generation=23 at b05914f1229d proposed 2026-11-17T23:05:05.876506Z
Floor: .cruxible/floor at b05914f1229d, current
Vocabulary file: .cruxible/vocabulary.yaml at 7ad067b7d160, current
You: owner, can author
Kinds (3):
  catalog.decision  subjects=1  fields=decided_on,governs,slug,status,summary
  catalog.part  subjects=3  fields=category,fits,name,price,replaces (+1)
  catalog.vehicle  subjects=1  fields=make,slug
Artifacts: claim_types=15 documents=4 operations=2 captures=16 capture_contracts=5 capabilities=8 claims.accepted=16
Attention: next=0 open_proposals=0 (workspace rows not counted: next)
Next:
  cruxible orient --kind catalog.part
  cruxible query catalog.part --select category,fits,name --limit 10
  cruxible orient --section operations
~~~

The `next=` count covers accepted state only, and the line says so: rows that
come from the workspace (a drifted citation, a modified Document, a stale
block, the vocabulary file) are not counted there. Run `next` for the whole
queue.

`orient --kind K` reads one kind in full, each field with its value type,
cardinality, evidence and counts:

~~~text
$ cruxible orient --kind catalog.part
...
Kind catalog.part  subjects=3  evidence=cruxible.coordinator-self-source-v1
  category  one  enum[brakes|filters|wipers|lighting]  claims=1  subjects=1
  fits  many  subject<catalog.vehicle>  claims=2  subjects=2
  ...
  price  one  int{0..}  claims=0  subjects=0  evidence=web.search-results
  ...
~~~

`orient --section S` pages one family (claim_types, queries, lines, documents,
generations, graph, pins, …).

### 2. See what needs attention

`next` lists what is wrong or waiting, most urgent first, each row with the
exact repair: drifted or stale evidence, disagreements, uncovered Claims,
proposals waiting for approval or activation, stale proposals, stale pages,
Line gaps, Trigger
instants missed while no daemon ran (`trigger_instants_missed`) and inbox
items. Work it top down,
judging each repair rather than running it blindly. When it's clear, `audit`
ranks the Claims most worth verifying. [Keeping knowledge
current](keeping-knowledge-current.md) goes through every family.

A session can start with a live signal from the attached instance before it
touches code. `cruxible hook session-start`, run as a Claude Code
`SessionStart` hook (or any host's equivalent that adds a command's output to
the session), prints a three to five line attention summary when the attached
instance has drifted citations, stale dependencies, unread inbox items, or
proposals awaiting this session's review:

~~~text
Cruxible attention in inst_8c2f0a41d9e7b356:
- 2 drifted citations
- 1 proposal awaiting review
Run `cruxible next` for the rows and their repairs before related work.
~~~

When the queue is clean, it prints one quiet orientation line naming the
attached instance, accepted claim count, and live Subject kinds so a new
session still knows Cruxible tracks this workspace (pass `--quiet-when-clean`
if you prefer silence on a clean queue):

~~~text
Cruxible attached (inst_8c2f0a41d9e7b356: 48 claims across decision, invariant; queue clean). Check `cruxible orient` or `cruxible query` before decisions or re-deriving settled facts.
~~~

It always prints nothing and exits 0 in a folder with no attached workspace,
when no daemon is answering (it never starts one), on any error, or on a read
slower than `--timeout` (default 8 seconds). Install it once per project:

~~~bash
cruxible hook install                                  # .claude/settings.json (Claude Code)
cruxible hook install --active                         # also check events on each prompt
cruxible hook install --harness codex --active         # .codex/hooks.json (approve once via /hooks)
cruxible hook install --harness gemini --active        # .gemini/settings.json (--format gemini)
cruxible hook install --harness antigravity --active   # .agents/hooks.json (--format antigravity)
cruxible hook install --print                          # JSON snippet without writing
cruxible hook install --command "uvx cruxible hook session-start"
~~~

`cruxible hook session-start` and `cruxible hook check` accept `--format`
(`text`, `gemini`, `antigravity`, `cursor`, `copilot`, `cline`) so any
hook-capable harness can consume their output directly without shell or `jq`
wrappers:

- **Cursor** (`.cursor/hooks.json` — `sessionStart` injects `additional_context`;
  Cursor's `beforeSubmitPrompt` is currently gate-only and does not inject context):

~~~json
{
  "version": 1,
  "hooks": {
    "sessionStart": [
      { "command": "cruxible hook session-start --format cursor", "timeout": 15 }
    ]
  }
}
~~~

- **VS Code / GitHub Copilot** (`.github/hooks/cruxible.json` — both events
  inject `additionalContext` in VS Code Agent; Copilot CLI uses `sessionStart`
  and drops `userPromptSubmitted` stdout):

~~~json
{
  "version": 1,
  "hooks": {
    "sessionStart": [
      { "type": "command", "command": "cruxible hook session-start --format copilot" }
    ],
    "userPromptSubmitted": [
      { "type": "command", "command": "cruxible hook check --format copilot" }
    ]
  }
}
~~~

- **Cline** (executable scripts `.clinerules/hooks/TaskStart` and
  `.clinerules/hooks/UserPromptSubmit`):

~~~bash
#!/usr/bin/env bash
exec cruxible hook session-start --format cline   # TaskStart (use `hook check` for UserPromptSubmit)
~~~

For every coding-agent harness (Codex, Cursor, OpenCode, Windsurf, Gemini CLI,
or Claude Code, with or without session hooks), add a short reminder to your
repo's `AGENTS.md`, `CLAUDE.md`, or `.cursor/rules/` so new sessions check
Cruxible even when the `next` queue is clean:

~~~markdown
## Project state (Cruxible)
This repo tracks settled decisions, tasks, and cited facts in Cruxible.
- Start with `cruxible orient`, `cruxible next`, and `.cruxible/floor/changes/INDEX`
  (or the optional Cruxible MCP tools) before making decisions or re-deriving settled facts.
- Before editing a file that may back a ruling, check
  `cruxible backlinks --file PATH` (or `cruxible backlinks --section FILE#Heading/Path`).
- Before revising a foundational Claim, inspect downstream impact with
  `cruxible get kind/id#field --detail dependents`.
- Record settled rulings and status changes in Cruxible (via `cruxible python`
  and `cx.tx(...)`, or CLI `set`/`write`) instead of adding parallel Markdown plans.
~~~

### 3. Read what the task needs

Cheapest first ([Asking questions](asking-questions.md)):

- **Recent changes (`changes/INDEX`)**: read `.cruxible/floor/changes/INDEX`
  first for "what changed recently?". It lists the last 25 accepted generations
  newest-first (`gen <seq>`, timestamp, actor, human `kind/id#field` refs, and
  single-line rationale), so you never need to scan `changes/*.json` or
  `manifest.json` (`manifest.json` is a `< 1 KB` root header; per-file SHA-256
  hashes live in `checksums.json`).
- **Grep the floor** to find things by name. `.cruxible/floor/current/<kind>/INDEX`
  gives one tab-separated row per Subject of that kind,
  `.cruxible/floor/current/<kind>/<id>.yaml` holds one Subject per file, and
  `.cruxible/floor/ontology/` describes every kind and field. Without a shell,
  `query --contains TEXT` searches every value.
- **`query`** answers across many Subjects as rows with flags: `--where`,
  `--select`, `--follow`, `--order-by`, or a saved question with `--name` and
  `--param`. When a page is truncated, `cruxible query` emits a 1-line filter
  hint (`--where` / `--limit`) so you narrow rather than paging blindly. A
  wrong kind, field or enum member is refused with the nearest valid names,
  never answered empty.
- **`get`** reads one thing by any reference you have seen (`kind/id#field`,
  `kind/id`, a 12-hex `CLM-` handle, a definition such as
  `ClaimType:catalog.part.fits`, a proposal ID), with `--detail
  evidence|why|history|dependents|proof` going deeper. `cruxible get
  kind/id#field --detail dependents` returns bounded downstream dependent
  Claims (`based_on` / `derived_from`, default up to 50 nodes and 10 levels,
  flagging truncation if cut) without manual graph crawling.
- **Human-readable Claim refs and 12-hex handles**: `kind/id#field` refs work
  across `get`, `next`, `query`, `backlinks`, and floor cards/INDEX. Default
  CLI, SDK, and MCP output prints 12-hex `CLM-` short handles; pass
  `--full-ids` on the CLI when full 32-hex IDs are needed.
- **File and section reverse citations (`backlinks`)**:
  - `cruxible backlinks --file PATH` (or source ID) lists every live Claim
    citing that file across whole-file, line-span, anchor, snapshot, and
    section citations (paginated, O(limit)).
  - `cruxible backlinks --section FILE#Heading/Path` lists live Claims resting
    on that section with live workspace drift.

The floor follows accepted state shortly after each change; confirm with
`get` or `query` before you act. A page or table in a document can be behind
the state it reflects: before relying on one, check `next` for a stale block
on it and read the Claims behind it instead.

In a summary (a `query` cell, a card, a write's before and after) a string
over 500 characters is a `TruncatedText` (`truncated`, `preview`, `length`,
`read_whole`), never the value. `read_whole` is the exact read of the whole
value, pinned to the generation the preview came from (`cx.read_whole(preview)`
in the SDK).

### 4. Act

- **Values**: `set`, `add`, `retire`, and `write` for several changes as one,
  each with a `because` and, where you have it, evidence ([Building team
  knowledge](building-team-knowledge.md), [Evidence and
  admission](evidence-and-admission.md)). Check `WriteOutcome.blast_radius`
  (and the blast-radius summary printed by CLI/MCP writes) when revising or
  retiring a Claim that downstream Claims depend on.
- **Governed sources (`cruxible source ...`)**: workspace files, remote URIs,
  and external snapshots are registered directly in the accepted ledger rather
  than managed primarily through `.cruxible/files.yaml`:
  - `cruxible source add PATH [PATH ...]` registers one or more workspace files
    atomically with auto-derived IDs; pass `--id ID PATH` for an explicit
    source ID, or `--id ID --uri URL --provider NAME` for a remote source.
  - `cruxible source ingest PATH` uploads an external local file (UTF-8 or
    binary, up to 16 MiB) into CAS as an immutable snapshot (`--replace`
    advances a named slot and triggers incremental `citation_drifted`); inline
    one-step citations use `--evidence-snapshot` or `cx.snapshot(...)`.
  - `cruxible source list|show|remove|export|plan|apply` inspects and syncs the
    registry. `.cruxible/files.yaml` is an optional Git-tracked declarative
    view, and `cruxible source apply` migrates legacy `files.yaml` catalogs.
- **Notes**: write the reasoning into a document section in the same `write`
  as the Claims that cite it (`cx.section(FILE, heading=..., body=...)` as
  `evidence=`, or `set --section FILE#Heading --section-body ...`); a Subject's
  `get` card points to the notes about it, and `cruxible section
  FILE#Heading/Path` reads one ([Documents and notes](documents-and-notes.md)).
- **Definitions**: kinds and fields go through the vocabulary file
  (`.cruxible/vocabulary.yaml`: `vocabulary export`, edit, `plan`, `apply`);
  saved queries, CaptureKinds and automation go through authoring ([Evolving
  your vocabulary](evolving-your-vocabulary.md), [Lines and
  automation](lines-and-automation.md)).
- **Proposals**: review the exact candidate before anyone signs it ([Review
  and governance](review-and-governance.md)).

### 5. Check

Every write reports each change's verdict and, when revising or retiring a
Claim with downstream dependents, its `blast_radius` (`WriteOutcome.blast_radius`
in the SDK). Anything other than `supported` is a signal, not a success:
`uncovered` usually means the field's rules don't admit your evidence for that
role. Run `next` again after a batch of work.

## Writing from the SDK

An agent with a code environment writes here. `cruxible python script.py` (or
piped via `cruxible python -`) runs the script with the CLI's own SDK, so
nothing is installed in the agent's repository and the SDK always matches the
CLI:

~~~python
from cruxible_client import Cruxible

with Cruxible.connect() as cx:
    print(cx.orient())
~~~

The value verbs on each surface:

| | One change | Several, atomically |
|---|---|---|
| SDK | `cx.set(...)`, `cx.retire(...)`, `cx.rebind(...)`, `cx.repin(...)` | `with cx.tx(because=...) as tx:` (`tx.schema`, `tx.put`, `tx.update`, `tx.rebind`, `tx.repin`, `tx.retire`, `tx.note`, `tx.stage`) |
| CLI | `cruxible set`, `add`, `retire`, `rebind` | `cruxible write FILE` or `write -` |
| MCP (optional) | `cruxible_write` (one `set` or `retire` change) | `cruxible_write` (`create`, `set`, `add`, `retire`, `rebind`, `about`, `docs`, `definitions`) |

An atomic transaction can author the note and the Claim that cites it together:

~~~python
from cruxible_client import Cruxible

with Cruxible.connect() as cx:
    check = cx.section(
        "docs/fitment.md",
        heading="af-208 on the 2019 Civic",
        under=("Fitment notes",),
        body="Fitted at the shop on 2026-10-21: no issues.",
    )
    with cx.tx(because="Fitment check at the shop.") as tx:
        tx.update_raw(
            "catalog.part",
            "af-208",
            fits=["catalog.vehicle/honda-civic-2019"],
            cite=check,
        )
    outcome = tx.receipt.outcome
    outcome.status                                    # 'accepted'
    [(c.field, c.after, c.verdict) for c in outcome.changes]
    # [('fits', 'catalog.vehicle/honda-civic-2019', 'supported')]
~~~

For MCP-only clients, the same write is one `cruxible_write` call:

~~~json
{
  "because": "Fitment check at the shop.",
  "subject": "catalog.part/af-208",
  "docs": [
    {
      "op": "append",
      "id": "check",
      "file": "docs/fitment.md",
      "under": ["Fitment notes"],
      "text": "## af-208 on the 2019 Civic\n\nFitted at the shop on 2026-10-21: no issues.\n"
    }
  ],
  "changes": [
    {
      "op": "add",
      "field": "fits",
      "value": "catalog.vehicle/honda-civic-2019",
      "evidence": {"kind": "section", "ref": "check"}
    }
  ]
}
~~~

A Subject the write creates is part of the same transaction: `tx.put(...)` (or
`tx.put_raw(...)`) returns a typed `Ref[S]` you can pass directly as an edge target
or to `tx.note(..., about=[ref])` in the same `with cx.tx(...) as tx:` block (in a
low-level batch, `batch.create(kind, key=...)` does the same; `create` changes over
MCP and in a CLI write file). A key is the value of a kind's one key, or
`{field: value}` for each key field.

`cx.section(..., replace=True, expect=digest)` (or `replace_section(..., expect=digest)`
on a prose-only batch) replaces a section only if nobody
changed it since you read it. Each write accepts in the same call when the
approval policy and your tier allow it; otherwise the outcome says `awaiting
approval` and names who may approve. `dry_run` runs every check and writes
nothing; `accept="never"` stops at a proposal; a write refuses if the field
changed since the coordinate you read at.

### Typed `Subject` models and `cx.tx`

Declare plain typed `Subject` subclasses (or import generated ones from
`.cruxible/schema.py`) so names, types, `Literal[...]` enums, and `Ref[K]`
targets are checked statically by `pyright`:

~~~python
from typing import Literal
from cruxible_client import Cruxible, Subject

class Part(Subject):
    kind = "catalog.part"
    title: str | None = None
    category: Literal["brakes", "filters", "lighting", "wipers"] | None = None

part = cx.get(Part, "bp-1142")         # plain Python attributes on Part
part.category                          # 'brakes'
part.proof("category")                 # winning ClaimView provenance
cx.list(Part, category="brakes")       # list[Part]
~~~

A single-field update uses `cx.set(...)` or `tx.update(...)`:

~~~python
cx.set("catalog.part/bp-1142", "title", "Front brake pads, semi-metallic", because="Acme's corrected box label.")
# accepted (generation 16, 46713fb47b64)
~~~

To send several Subjects' changes, linked notes, or new vocabulary (`tx.schema(...)`)
in one atomic proposal, use `with cx.tx(because=...) as tx:`:

~~~python
with cx.tx(because="New rotor line from Acme's 2026 list.") as tx:
    rotor = tx.put_raw("catalog.part", "rt-500", title="Front brake rotor", category="brakes")
    tx.update_raw("catalog.part", "bp-1142", replaces=[rotor])
    tx.note(
        "docs/fitment.md",
        heading="rt-500 intake",
        under=("Fitment notes",),
        text="Catalogued from Acme's 2026 list.",
        about=[rotor],
    )
~~~

`.cruxible/schema.py` holds the accepted vocabulary as plain `Subject` classes
and `Patch` `TypedDict`s, so an editor or `pyright` checks real names; floor
delivery keeps it current, and `cruxible stub` writes one. `cruxible python script.py`
runs an SDK script with the CLI's own interpreter and connection from any repository,
and `cruxible python --check script.py` type-checks it against the vocabulary
(`from schema import ...`). Low-level APIs live in `cruxible_client.advanced`.

### Definitions

`with cx.tx(because=...) as tx:` collects schema definitions (`tx.schema(...)`),
low-level definitions (`tx.add_definitions(...)`), pipelines (`tx.stage(...)`),
and value changes (`tx.put(...)`, `tx.update(...)`, `tx.put_raw(...)`) into one
atomic change set that lands whole or not at all. Low-level definition inputs
(`SubjectKindInput`, `ClaimTypeInput`, `ContractInput`, `CapabilityInput`,
`CaptureContractInput`, `ProcedureInput`, `LineInput`, `ProcedureMandateInput`,
`TriggerInput`, and schedule types) live in
`cruxible_client.contracts.authoring.inputs` (with `Sequence` in
`cruxible_client.authoring.procedures` and `item_ref` in
`cruxible_client.contracts.refs`):

~~~python
with cx.tx(because="Record a fitment finding as a note.") as tx:
    tx.put_raw("catalog.note", "af-208-civic-fit", about=["catalog.part/af-208"], role="observation")
tx.receipt.status                  # 'accepted'
~~~

`accept="never"` keeps the proposal open for review, and `dry_run=True` checks
without submitting. On the CLI, pass a JSON or YAML document (or `-` from stdin)
with `definitions` and/or `changes` to `cruxible write FILE|-` (`cruxible write
--schema` prints the full JSON schema).

### Evolving vocabulary

The ordinary way to change kinds and fields is the vocabulary file:
`cruxible vocabulary export` writes `.cruxible/vocabulary.yaml` from accepted
state, you edit it, `plan` shows what would change (and the Claims an enum
mapping moves), and `apply` submits it as one change set. The SDK spelling is
`cx.vocabulary.export()`, `.plan()` and `.apply()`.
`orient` and `next` say when the file is behind accepted state
(`vocabulary_file_behind`); `vocabulary export` repairs it. [Evolving your
vocabulary](evolving-your-vocabulary.md#the-vocabulary-file) has the format.

Citations need no rule: a field admits your own words and passages of
registered workspace files, sections, and ingested snapshots unless it requires
captured evidence.
A field backed by a particular kind of source lists its shaped
CaptureContracts in `evidence: [CONTRACT, ...]` (vocabulary file, `claim-type
propose`, or the SDK's `field(..., evidence=[...])`); `captured` then means a
Capture under one of them
([Evidence and admission](evidence-and-admission.md#writing-a-fields-rules)).

Choose evidence whose coverage matches the Claim. `FileEvidence` and
`SectionEvidence` track the exact bytes of a call site, configuration value,
or documented ruling. For “nowhere in `src/`” or a negative reachability
judgment, cite a [scope-backed Capture](evidence-and-admission.md#scope-backed-scans-for-negative-claims)
that records the scope, query or analyzer, and the matches. A complete scan
with `matches: []` supports verified absence. An unrun or incomplete scan
leaves the answer `unknown`. On a rerun, a match in a new file can surface in
`cruxible next` through an attestation citing the new Capture. External
changes outside cited passages and scanned scopes can go unnoticed.

For a change that needs a judgment per Claim, the SDK states it directly.
Stage a `ClaimTypeSuccessionInput` via `tx.add_definitions(...)` inside
`with cx.tx(because=...) as tx:` to change a field together with what happens to
every Claim written under it, so "I need this distinction, and here is
everything it changes" lands as one generation.
The successor names its predecessor and pins its current digest. Each
dependent takes one disposition:

| Helper | What the dependent becomes |
|---|---|
| `carry(claim)` | Re-pinned to the successor, otherwise unchanged. |
| `rescind(claim)` | Retired as `was-rescinded`, keeping the statement it was accepted with. |
| `retire(claim, reason=..., effective_until=...)` | An attributed retirement (`was-wrong`, `was-rescinded`, or `superseded`). |
| `re_author(claim)` | Said again by a sibling Claim member of the same set (`revises=` that Claim), under the successor. |

A successor that changes `object_kind` can't carry anything. [Evolving your
vocabulary](evolving-your-vocabulary.md) has a worked example and what each
kind of change costs.

## Approving

Approval signs locally and sends only the public signature. `cruxible proposal
approve` and `cruxible_proposal_approve` do it in one call. The MCP tool signs
as the principal its server acts as: the owner by default, the reviewer when
the server's environment sets `CRUXIBLE_PRINCIPAL_ID=reviewer`. The key is
found by the lookup in [Connect](#connect) (`CRUXIBLE_PRINCIPAL_KEY` names one
explicitly, and `CRUXIBLE_MCP_KEY_DIR` a directory of keys); no tool argument
takes a key.

Pass the candidate digest you reviewed (`candidate_digest`, the CLI's
`--candidate-digest`, the SDK's `reviewed=`). If accepted state moved since,
the daemon has proposed the change again at the head as a new proposal, and
the old one reads `superseded` with `superseded_by`. With the digest, approve
then refuses `cruxible.approval.reviewed_candidate_changed`, names the new
proposal, says whether its members are identical, and signs nothing: review
the new proposal and approve it. Without a digest, approve signs the new
proposal in the same call when its members are identical.
A signer outside the MCP process approves through the CLI (`cruxible proposal
approve`) or the Python SDK.

Review the candidate first: `proposal review` (MCP `cruxible_proposal_review`,
SDK `str()` of the summary) prints each value change with what it cites and
the cited text, then one block per definition; page long proposals with
`changes_from` and `definitions_from`. On the CLI, `proposal review --json`
returns a compact summary by default (counts, `candidate_digest`, governance,
definitions, and counts-only blast radius); add `--include-changes`,
`--include-groups`, `--include-blast-radius`, or `--expand all` when full
detail is needed. `--detail` gives the `git diff` command
for the ledger. An agent with no attached workspace reads the same branches
from the ledger mirror (`mirror_url` in `orient --json`).

The reviewer is a different agent from the author, in its own session and as
its own principal, even with auth off and a policy that allows self-approval.
An author who wants that review writes with `--no-accept` (`accept="never"`):
the proposal waits as `ready_to_activate`, and `next` lists it. The reviewer
runs `proposal review`, then `proposal approve` (signs, and activates when
nothing else is required) or `proposal activate`. [Review and
governance](review-and-governance.md#a-second-agent-reviews) shows both
sides.

## Automation

Lines run Procedures on schedules and events; the [Lines and
automation](lines-and-automation.md) guide walks through one. From the SDK:

- A Procedure is authored in one typed form, the `ProcedureSpec` (JSON over
  MCP/HTTP, YAML on the CLI). In Python, import `Sequence` (from
  `cruxible_client.authoring.procedures`), `ContractInput`, `CapabilityInput`,
  `LineInput`, `ProcedureMandateInput`, and `TriggerInput` (from
  `cruxible_client.contracts.authoring.inputs`), `CaptureContractInputRecord`
  (from `cruxible_client.contracts.capture_contract_inputs`), and `item_ref`
  (from `cruxible_client.contracts.refs`), and stage them atomically via
  `with cx.tx(because=...) as tx: tx.add_definitions(...)` (or `tx.stage(pipe, ...)`
  for declarative `cx.pipeline(...)` reducers).
  `Sequence` provides `read`, `call` (fetch, then derive), `extract`,
  `transform` (filter and dedupe), `claims` and `inbox` steps, typed references
  (`handle["field"]`) and typed predicates (`eq`, `gt`, `present`, `all_of`, ...),
  with `.preview()` before submitting. Every other step kind refuses
  `procedure_step_closed`: computation lives in a provider derive. Each slot
  names a capability (`slots={"read": {"capability": "workspace.file@1"}}`),
  never a provider; `orient --section capabilities` lists them. An extract
  names a record set of its CaptureKind's layout (`records="parts"`).
- `cx.line(name).run()` runs a Line once; `.enable()` lets its Triggers fire.
- `cx.accepted_procedure(name)` reads one: `.run(input=...)` for a direct run,
  `.measure(run=...)` and `.readings(...)` for its measurements.
- Read what a Line posted with `inbox list` and `inbox get`, and record your
  judgment with `inbox link`, `dismiss` or `ack`: the inbox never changes
  accepted state. An inbox item is a call for attention, not storage. When the
  list already exists as state (a Query) or as evidence (a Capture), a Line
  posts one summary item pointing at it; it posts one item per element only
  when each needs its own decision that is recorded nowhere else.

## Operating rules

1. Treat accepted coordinates as state and proposals as provisional. A
   proposal isn't accepted state, and an approval isn't activation.
2. Read before you write: check `.cruxible/floor/changes/INDEX` for recent
   generations, grep `.cruxible/floor/current/<kind>/INDEX` or run `query` for
   an existing Subject or Claim before creating an adjacent one, check
   `cruxible backlinks --file PATH` before editing a cited file, and inspect
   `cruxible get kind/id#field --detail dependents` before revising a
   foundational Claim.
3. Cite where a value came from. Your own words are the default evidence; a
   file passage, section, ingested snapshot, or Capture is checkable. Check the
   verdict and `WriteOutcome.blast_radius` on every write.
4. Record disagreement as signed examination
   (`cruxible claim attest CLAIM --contradict --capture CAP-...` or
   `--because "..."`, or `--support` / `--unsure`), never as an inverse field.
   `claim attest` does **not** rebind drifted citations (use `cruxible rebind`
   to clear `citation_drifted`) and does **not** refresh `based-on` pins (for
   `claim_dependency_stale`, inspect the upstream change with `cruxible get ...
   --detail dependents` or `--detail why`, then revise and re-pin with
   `--based-on` or retire the Claim).
5. Put reasoning in a document section the Claim cites, not in a field.
   Measurements belong in a Procedure's readings, never in a title.
6. Make one `write` per checkpoint, with one `because`.
7. Before relying on a page, check `next` for a stale block on it.
8. Review the exact candidate before you ask anyone to sign it.
9. Never request, transmit, or place a private key in a repository or a tool
   argument.
10. Treat a repair a diagnostic names as an invitation to a governed
    operation, never as authority.
11. Handle each typed result: a write can be refused, a proposal can go stale,
    an activation can lose a race. Stop and surface the refusal rather than
    retrying blindly.

[Building team knowledge](building-team-knowledge.md) explains the modeling
rules behind several of these.

## Fail closed

Stop and surface the typed refusal when:

- the accepted head moved under a write or a proposal (`readmit` or rebase,
  then decide again);
- a candidate or compiler digest differs from the one you reviewed;
- an approval requirement is unsatisfied;
- a principal is revoked, inactive, or outside its authority;
- a source file escapes its declared root or is a symlink;
- a requested detail is not served;
- a coordinate is provisional where accepted state was requested.

Recovery is a governed principal operation, not a bypass for ordinary
approval.
