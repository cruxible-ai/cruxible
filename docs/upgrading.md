# Upgrading

Two kinds of change reach an instance, and they move separately:

- **Software** is the `cruxible` package and its daemon. Installing a new
  release and restarting the daemon never changes accepted state.
- **The compiler** is the set of rules that interprets accepted state. Adopting
  a new compiler revision is a governed change to the instance: it is proposed,
  approved and activated like any other change.

Most releases only need the first. A release that adds a compiler revision also
offers the second, and `cruxible next` says when one is available.

## Same name, new meaning

Some names 0.3.2 shipped are used again with a different meaning. These names
are reused; review 0.3.2 scripts and allowlists against the new meanings
before enabling them.

| Name | In 0.3.2 | Now |
|---|---|---|
| `cruxible init` | Initialized a config-authority instance in the project's `.cruxible/` | Creates a daemon host when none is selected, bootstraps its governed state (owner principal, genesis) and attaches the worktree |
| `cruxible kit` | Installed and repinned bundled config kits | Builds, pulls, adds, upgrades and removes kit releases of definitions as governed change sets |
| `cruxible instance` | Managed config-authority instances | Decommissions a daemon-hosted instance |
| `cruxible query` | Ran a named query from the config | Runs a compact or named query over accepted state |
| `cruxible procedure` | Listed, showed, ran and withdrew config procedures | Runs and measures governed Procedures; `cruxible get Procedure:NAME` reads one |
| `cruxible_init` (MCP) | Initialized or reloaded a config instance | Removed from MCP. Run `cruxible init` in the CLI |
| `cruxible_query` (MCP) | Ran a named query | Runs a compact or named query over accepted state |
| `.cruxible/` in a project | The 0.3 instance directory (`instance.json`, `state.db`) | The workspace directory (workspace config, file catalog, floor, block stamps); a worktree whose `.cruxible/` holds a 0.3 instance is refused until it moves aside, and so is one whose `.cruxible/` is, lies inside or holds the daemon state root (`~/.cruxible` or `CRUXIBLE_STATE_ROOT`) |

## What the compiler is

The compiler turns the accepted ledger (the Claims, ClaimTypes, Procedures,
Documents and contracts in its Git tree) into the projection that reads,
explanations and proofs use. It also fixes which artifact kinds and format
versions are legal.

Each compiler revision is identified by its digest, and that digest is part of
every accepted coordinate. So a read or proof always names the rules that
interpreted the state it came from. Each accepted generation keeps the compiler
it was accepted under.

## Update the software

1. Install the new release the same way you installed Cruxible:

   ~~~bash
   pip install --upgrade cruxible     # or: uv tool upgrade cruxible
   ~~~

   From a source checkout, `git pull` and `uv sync --all-packages --all-extras`.

   For a container, pull the new [runtime image](hosted-runtime-image.md).

2. Restart the daemon so it runs the new code:

   ~~~bash
   cruxible server restart
   ~~~

   A start after a release can migrate derived state before the daemon
   answers: evicting projection pieces past retention, compacting a loose
   ledger, rebuilding a missing head projection, and (just after it starts
   serving) building the `next` facts from nothing. On a large instance each
   can take minutes. The daemon logs a start line and a done line with counts
   and elapsed time for each (`startup_step_started` and
   `startup_step_finished` in `STATE_ROOT/daemon/logs/server.log`);
   When the daemon runs on this machine, `server restart` prints them while
   it waits, and each one restarts its `--timeout`; `cruxible server status`
   against a daemon that is still starting (it answers nothing until every
   instance has opened) says which step it is on rather than only failing to
   connect. A foreground `cruxible server start` prints them too.

3. Check the instance:

   ~~~bash
   cruxible next
   ~~~

   `next` prints any status facet that needs attention before its rows. After
   a restart, built-in workers resume from where they stopped; a worker whose
   state was written by an earlier release rebuilds that state, and its
   findings are complete again once it has caught up. Enabled Lines stay
   enabled and watch forward from the restart; time the daemon was down needs an
   explicit `cruxible line evaluate ... --dispatch`, which `cruxible next` names per gap (see
   [Recovering missed work](lines-and-automation.md#recovering-missed-work)).

If `next` prints nothing about the compiler (in `--json`, `status.compiler.state`
is `current`), the upgrade is done.

## Adopt a new compiler revision

When the running daemon installs a newer compiler than the instance's accepted
head uses, and an explicit upgrade path exists between them, `next` reports the
`compiler` facet as `upgrade_available`, and its repair is the bare command:

~~~bash
cruxible compiler upgrade
~~~

With no `--to`, the upgrade targets the compiler the daemon runs and is named
`upgrade-to-<revision>` (for example `upgrade-to-based-on-observation-carry`). The
proposal pins that compiler's full digest, bound to the exact accepted head,
and its preview and review show the digest. `--to DIGEST` and `--name NAME`
override either default. The proposal is admin-only.

### Back up first

Activating a compiler upgrade is one-way. The accepted head then names the new
compiler, and a daemon serves an instance only through the compilers it
installs: an earlier release replays the upgrade on open, finds a target it does
not install, and refuses to open or serve the instance. No upgrade path leads
back. The upgrade's preview, proposal and review say so in a typed
`compiler_upgrade` notice (`one_way: true`).

So before you activate, stop the daemon and copy, from the state root
(`CRUXIBLE_STATE_ROOT`, else `~/.cruxible`):

- the instance directory, `instances/INSTANCE_ID/`, except `projections/`:
  projections are derived and rebuilt from the ledger when the instance
  opens;
- the daemon registry and runtime credential store,
  `daemon/registry.db` and `daemon/runtime_credentials.db` (and
  `daemon/provider-secrets/` if Providers use secrets);
- the pinned trust roots, `trust/` (`trust/INSTANCE_ID.json` for this
  instance).

~~~bash
cruxible server stop
mkdir -p BACKUP/instances BACKUP/daemon
rsync -a --exclude projections/ ~/.cruxible/instances/INSTANCE_ID BACKUP/instances/
cp -p ~/.cruxible/daemon/registry.db ~/.cruxible/daemon/runtime_credentials.db BACKUP/daemon/
cp -Rp ~/.cruxible/trust BACKUP/
cruxible server start   # or however you run the daemon
~~~

To go back, stop the daemon, put these back in place, and install the earlier
release. Signing keys live outside the state root (see below) and are not
part of this copy.

### Upgrade in one command

~~~bash
cruxible compiler upgrade          # preview; at a terminal, asks to commit
cruxible compiler upgrade --yes    # commit without asking
~~~

Because activation is one-way, the command previews first when it would
activate: it prints the source and target compiler, the exact target digest,
the one-way notice, and the signing key it will use, and writes nothing. The
commit (`y` at the prompt, `--yes`, or `--commit --at OID` with the OID the
preview printed) proposes the upgrade, signs it with your key and activates
it, in one command, when nothing else is needed:

- you are an admin (proposing and activating a compiler upgrade both need
  it);
- you hold your signing key;
- the approval policy needs no other principal's approval.

A compiler upgrade settles only with at least one signed approval, whatever
the approval policy says; a policy that asks for none still needs one
signature. Under the default policy your own signature is that approval, so
the one command lands it. Activation then validates the full projection under
the target compiler before it advances the signed ledger; a projection that
does not validate leaves the instance on its current compiler.

Otherwise the command proposes the upgrade and stops, and its result
(`outcome` in `--json`) names the reason and the next step:

| Reason | Meaning | Next |
|---|---|---|
| `independent_approval_required` | The policy (`init --require-independent-approval`) needs an ordinary principal other than the proposer; your own signature never counts toward it, so nothing is signed. | That principal runs `cruxible proposal approve PROPOSAL_ID`; their signature completes and activates it (activation needs admin: a graph_write approver's signature is recorded and an admin runs `cruxible proposal activate PROPOSAL_ID`). |
| `signing_key_missing` | No signing key was given or found. | `cruxible proposal approve PROPOSAL_ID --key PATH` (see below). |
| `accept_never` | `--no-accept`: propose only. | `cruxible proposal approve PROPOSAL_ID`. |
| `activation_not_permitted` | Your signature was recorded; your credential cannot activate a compiler upgrade. | An admin runs `cruxible proposal activate PROPOSAL_ID`. |
| `head_moved` | Accepted state moved after the proposal was checked. | `cruxible proposal readmit PROPOSAL_ID`. |
| `recompiled`, `approvals_remaining`, `refused` | As named. | The `next` the result carries. |

The two-step path stays available: `cruxible compiler upgrade --no-accept`,
then `cruxible proposal review PROPOSAL_ID` and
`cruxible proposal approve PROPOSAL_ID` (the approval that completes it
activates it; `--hold` signs only, and `cruxible proposal activate` lands it
later).

### Your signing key

`cruxible init` generates the owner's Ed25519 key in a per-user custody
directory outside every workspace and the state root:
`$XDG_CONFIG_HOME/cruxible/keys/INSTANCE_ID/PRINCIPAL_ID/PRINCIPAL_ID.ed25519`,
by default under `~/.config`. It prints that path, writes `cruxible.env`
beside it (which exports `CRUXIBLE_PRINCIPAL_KEY`), and the CLI remembers those
settings and loads them itself. So after `cruxible init`, `compiler upgrade`
and `proposal approve` find the key with no flag, and say where they found it.
They look, in order, at `--key`, `CRUXIBLE_PRINCIPAL_KEY` (your remembered
settings set it; skipped when the process acts as another principal), the
settings remembered for the signer, the folder's identity record when it names
the signer, then that default directory. A principal added with
`cruxible principal add ID --key-dir DIR` keeps its key and settings in `DIR`;
`cruxible context use --principal ID` makes the CLI act as it. When no key is
found, the refusal names these commands and `--key`.

After activation, new generations are accepted under the new compiler and
authoring that needs it is accepted. Earlier generations keep their original
compiler, so reads and proofs at them are unchanged. The instance descriptor
keeps its genesis compiler; inspection reports the active compiler from
accepted history.

## Installed compilers

New instances start on revision 79 (`pipeline-code-staging`). The daemon
can upgrade any earlier revision in the table directly to this default.
You can update the software for security fixes while keeping your instance
on its recorded compiler. See the [security policy](https://github.com/cruxible-ai/cruxible/blob/main/SECURITY.md#supported-versions).

| Revision | Compiler | Status |
|---|---|---|
| 73 | `retiring-query-traversal` | active |
| 74 | `based-on-observation-carry` | active |
| 75 | `provider-credentials` | active |
| 76 | `source-registry` | active |
| 77 | `grouped-claims-terminal` | active |
| 78 | `merkle-node-v2` | active |
| 79 | `pipeline-code-staging` | active |

## Compiler deprecation notice policy

Shipped compiler revisions follow a minimum two-minor deprecation notice window
before retirement (`dd-compiler-deprecation-window-2-minors-2026-12-07`):

- No revision is removed in a patch release (`deprecated_in` and
  `removal_version` never share `(major, minor)`).
- Every retirement goes through an explicit `deprecated` state first (unless a
  recorded security override decision applies), carrying a decision ID, an
  entry in `DEPRECATION_REGISTRY` and `DEPRECATIONS.md`, and a `cruxible next`
  notice path.
- Pre-1.0 (`0.x`), `removal_version` must be at least two minor releases after
  `deprecated_in` (`removal_minor - deprecated_minor >= 2`, or crossing into
  `1.0.0+` with documented notice). Post-1.0 (`1.x+`), retirement requires a
  major version bump (`removal_major > deprecated_major`) with at least two
  minor releases of notice.

## Compilers in 0.8.0

The 0.8.x line writes compiler revision 79 (`pipeline-code-staging`) at genesis and
retains earlier shipped revisions (`73`–`78`) as active upgrade sources:

- Revision 79 (`pipeline-code-staging`, genesis default): admits single-proposal
  executable pipeline Provider staging (`cruxible-provider-v8`) pinning CAS
  single-file stdlib `.py` sources (`cas_python`) or inert `.whl` packages
  (`cas_wheel`) by `source_digest`, with static-only pre-approval validation
  and ADMIN-gated activation before `main` advances.
- Revision 78 (`merkle-node-v2`): switches semantic manifest
  Merkle interior hashing for accepted generations `1+` to
  `playbill-merkle-node-v2` (canonical 16-way interior chunking via
  `playbill-merkle-chunk-v2` and `playbill-merkle-root-v2`) for `O(log N)`
  single-Claim inclusion proofs and incremental updates across both sharded
  `claims/{ab}/` and unsharded `subjects/{kind}/` directories, while keeping
  generation `0` (genesis) pinned to `playbill-merkle-node-v1` across all
  compiler revisions and preserving the frozen `playbill-merkle-node-v1`
  verifier untouched for revisions 73–77.

## Compilers in 0.7.0

The 0.7.x line wrote compiler revision 77 (`grouped-claims-terminal`) at
genesis and installed three revisions added for 0.7.0:

- Revision 75 (`provider-credentials`): admits Provider builds that declare
  operation secret slots (`cruxible-provider-v7`, only on `external_read` and
  `external_mutation` operations; pure operations refuse secret slots) and
  Lines that bind those slots to logical local custody references
  (`cruxible-line-v9`). Secret-free builds and Lines remain
  `cruxible-provider-v6` and `cruxible-line-v8` with unchanged digests. Adding
  a new secret slot to an operation during a `provider move` demotes carried
  `settle` Mandates (`secrets_widened`), while rotating credential epochs in
  local custody (`cruxible secret set REALM/NAME`) never touches governed Lines
  or Mandates.
- Revision 76 (`source-registry`): admits governed evidence source
  registrations (`sources/<source_id>.json`, `cruxible-source-v1`), static
  universal-CAS snapshot evidence (`snapshot=True`, `--evidence-snapshot`), and
  re-binding onto an already-held citation.
- Revision 77 (`grouped-claims-terminal`): admits atomic
  grouped-target Claims terminals (`graph_format=9`) preserving graph rule R5.

The 0.7.x line also served revisions 73 (`retiring-query-traversal`, 0.5.x)
and 74 (`based-on-observation-carry`, 0.6.x). Existing instances kept their
recorded compiler until an explicit upgrade. On instances below revision
76, workspace-file citations and note writes skip automatic governed source
registration and keep recording newly cited or created files in local
`.cruxible/files.yaml`.

## Compilers in 0.6.0

This release writes compiler revision 74 (`based-on-observation-carry`) at
genesis. Revision 74 admits a `based-on` Claim pin (a judgment pinning the
exact version of the observation it rests on; a later revision or retirement of
that observation leaves the judgment live and lists it in `next` as
`claim_dependency_stale`), keeps an observation-only settle grant, with an
enabled Line's enablement, across a pure, non-widening `provider move` (below),
and admits an ordered enum (`ordered: true`, members ranked lowest first).

It also serves revision 73 (`retiring-query-traversal`, the compiler 0.5.0 and
0.5.1 record), as the source of one upgrade edge: an instance created by 0.5.x
opens, keeps working under revision 73's laws (what revision 74 adds refuses,
for example `cruxible.authoring.based_on_requires_compiler_upgrade` and
`cruxible.authoring.ordered_enum_requires_compiler_upgrade`), and
reports the compiler facet `upgrade_available` until `cruxible compiler
upgrade` moves it to revision 74. No edge leads back, and any other target
refuses `cruxible.compiler_upgrade.unsupported_transition`. An instance created
by an earlier build (any 0.3.x release, or an unshipped development build,
including one on revision 72 `one-capture-per-citation`) records another
compiler and is refused, never converted: the daemon answers
`cruxible.instance.reseed_required` and `cruxible host show` reports it
`reseed_required` (`compiler_lineage_not_writable`). Move it aside and
re-import its content into a fresh instance. A fresh instance starts with the
base kit installed ([Kits](kits.md#the-base-kit)), so a kit that requires
`base` installs on it directly.

### Provider moves and observation settle

A `provider move` carries each Mandate on a moved Line to the Line's
successor propose-only, unless (revision 74) all of these hold: the Line
changes only its slot bindings (same Procedure version, parameters and
acquisition); each moved slot's new operation serves every capability the old
one did under the same Contracts, with no wider `effect` (`pure` <
`external_read` < `external_mutation`), no endpoint the old one did not declare,
and no `may_truncate` the old one lacked; every ClaimType in the grant's scope
is observation-only; the grant creates no Subjects; and no live Mandate's
condition query reads a predicate in its scope. Then the grant keeps `settle`
with its terms unchanged, an enabled Line stays enabled on its successor, and
the move and `cruxible review` say "retains observation settle on …". Any
other carried settle grant names why it demoted. `provider install --move` and
`provider publish --move` carry the same way, with the new build's registration
in the same proposal. A `kit add` or `kit upgrade` always demotes.

### What else 0.6.0 adds

Two of these need revision 74; the rest work as soon as the software is
updated.

| Change | Where |
|---|---|
| `based-on` pins: `set`/`add --based-on`, `write --based-on`, `based_on` in the SDK, MCP and write files, naming a `CLM-...` id or `kind/id#field` (revision 74) | [write](cli-reference.md#set-add-retire-rebind-repin-and-write) |
| Observation settle kept across a pure, non-widening build move (revision 74) | [above](#provider-moves-and-observation-settle) |
| `cruxible provider publish FILE [--move]`: a provider from one file of `@derive` functions, built on the client with `cruxible-provider-runtime` 0.6.0 or later; `provider install --move` | [Lines and automation](lines-and-automation.md#a-pure-provider-in-one-file) |
| A pure operation's output committed as a `procedure_output` Capture | [Evidence and admission](evidence-and-admission.md#define-captured-evidence) |
| One observation settle grant: `scope: observations`, `cruxible line grant LINE --settle-observations` | [Lines and automation](lines-and-automation.md#one-grant-for-a-line-that-observes) |
| A mandate's `expires` as a span (`36h`, `90d`, `12w`, `1y`, `P90D`), with `valid_from` defaulted | [Lines and automation](lines-and-automation.md#write-the-line-its-trigger-and-its-mandate) |
| `cruxible line enable LINE... [--runbook RUNBOOK]` | [Lines and automation](lines-and-automation.md#running-on-a-schedule) |
| `cruxible init --require-independent-approval` alone creates the reviewer, its key in `$XDG_CONFIG_HOME/cruxible/keys/INSTANCE/reviewer` | [Review and governance](review-and-governance.md#setting-up-cosign) |
| A provider build's package, operations, effects and endpoints in `proposal review` | [Lines and automation](lines-and-automation.md#a-pure-provider-in-one-file) |

### Artifact formats

A ClaimType has one format (`cruxible-claim-type-v11`) with one evidence
policy (`cruxible-claim-evidence-admission-policy-v4`), and a Claim one artifact
(`playbill-claim-v4`). A Procedure has one format (`cruxible-procedure-v4`): its
input, params and output name governed Contracts, a Procedure carries no
Contracts of its own, each slot names a capability, and each extract names a
record set of its CaptureKind's layout. A provider package registers in
schema 3 ([Kits](kits.md#what-a-provider-package-declares)); a package in an
earlier schema is refused at install. Accepted state under an earlier format is refused with the
reseed answer above, never restated.

## Compiler facet states

| State | Meaning | What to do |
|---|---|---|
| `current` | The accepted head uses the compiler the daemon runs. | Nothing. |
| `upgrade_available` | The daemon runs a newer compiler with an explicit upgrade path from the accepted one. | Back up, then run the repair, `cruxible compiler upgrade`. |
| `no_upgrade_path` | The accepted compiler has no path to the running one, for example when the daemon is older than the state it serves. | Install a release whose daemon supports the accepted compiler. Nothing is proposed. |

Downgrades and unsupported transitions are refused.

## What an upgrade does not do

- Installing or restarting a daemon does not upgrade an instance.
- A compiler upgrade does not rewrite existing artifacts. Artifacts keep their
  original format and digests. Adopting a new format for an existing artifact
  is separate, governed authoring.
