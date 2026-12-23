# CLI reference

Every `cruxible` command, grouped as `cruxible --help` lists them. Run any
command with `--help` for its exact options; commands that offer `--json`
give machine-readable output.

## Global options

~~~text
--server-url TEXT
--server-socket TEXT
--instance-id TEXT
--principal-id TEXT
--env-file TEXT
--no-workspace
--no-autostart
--quiet
--json-compact
--version
~~~

Writes normally print their target on stderr. Pass `--quiet` before the command
to suppress that line. Commands with `--json` suppress it automatically.

`--env-file PATH` (or `CRUXIBLE_ENV_FILE=PATH`) loads allowlisted `CRUXIBLE_*`
variables from a file such as `DIR/cruxible.env` before target and principal
resolution. Explicit CLI flags and existing process environment variables always
take precedence; a file containing `CRUXIBLE_SERVER_BEARER_TOKEN` must be
owner-only (`0600`) and not a symlink, and naming a different principal never
loads another principal's key or token from the file.

Target resolution is component-wise and deterministic: explicit flags, then
`CRUXIBLE_SERVER_URL` / `CRUXIBLE_SERVER_SOCKET` / `CRUXIBLE_INSTANCE_ID` (from
the environment or `--env-file`), then
the attached workspace discovered from `CRUXIBLE_WORKSPACE` or by
walking up from the current directory to `.cruxible/coverage.json`, then the
remembered global context. Automatic walk-up stops after the home directory and
never crosses a filesystem boundary. `--no-workspace` or
`CRUXIBLE_NO_WORKSPACE=1` disables workspace discovery for recovery from a bad
ancestor binding. A workspace is attached when that file names an instance and
exactly one of `server_url` or `server_socket`; its root must agree with the root
of `.cruxible/files.yaml` when both exist. The global context is only a
fallback, its remembered instance remains bound to the transport on which it
was selected, and entering one workspace never retargets another.

When none of these names a daemon, the CLI uses the one answering at
`<CRUXIBLE_STATE_ROOT>/run/daemon.sock` (the socket the MCP adapter finds or
starts), reported as `transport=state_root`. It never starts a daemon itself.
For daemon commands, the CLI sends each request to the daemon that holds
the state. With no daemon, the command refuses and says how to start one
(`cruxible server start --socket <state root>/run/daemon.sock`).

`--principal-id` (or `CRUXIBLE_PRINCIPAL_ID`) names the principal this process
acts as; the CLI, SDK (`Cruxible.connect(principal_id=...)`) and MCP server all
send it with every request. The daemon checks that it names a registered, active
principal on the instance before any write and attributes the work to it; an
unregistered or revoked ID is refused on writes (`cruxible.identity.principal_absent`
/ `principal_revoked`) with the command that repairs it. Reads stay open, so an
agent can read (and `whoami` explains its standing) while its registration
awaits activation. With daemon auth off the principal ID is a
claim of identity, not authentication: every process of the same OS user is
equally trusted and could claim any principal. With auth on the bearer
credential decides who acts, and a principal ID that disagrees with it is refused
(`cruxible.identity.principal_claim_mismatch`). Approvals are unaffected either
way: they are signed with the principal's private key.

A request that names no principal acts as the implicit local operator
(`operator`), which is not a principal. It may not make a write whose record
names who did it: authoring and the write verbs, approve (submitting an
approval), activate, reject, withdraw and readmit, `capture erase`, `claim
attest`, `prediction propose` and `settle`, `instance decommission` and
`rebuild-next`, `provider install`, `publish`, `retire` and `move`, `kit build`, `add` and
`remove`, `compiler upgrade` and principal changes (`principal add`, `rotate`,
`recover`, `revoke`), `procedure measure` and `dispose`, `inbox ack`, `dismiss` and `link`, the block
declarations and observations `files add`, `block repin` and `block sync`
record, and every run it would start
(`procedure run`, `action run`, `line run`, `line evaluate`, `line dispatch`,
`runbook run`) refuse it with `cruxible.identity.principal_unconfigured` and
its repair (name a principal). `init`, `line enable` and `line disable`, and
Capture uploads stay open to it; writes that record no actor (ledger mirror
set, clear and publish, `body store`, `block depublish`) are unchanged. A
principal registered under the name `operator` acts like any other.

`CRUXIBLE_CLIENT_TIMEOUT_S` (default 180) bounds how long a client waits for a
daemon that has accepted a request. An SDK `Cruxible.connect()` reads only the
current head when it opens a session; it does not orient over the whole
accepted world, so no separate connect budget is needed. The variable is
refused, typed, unless it names a positive number of seconds. A timeout never
means the request failed: the daemon may still be running it, so verify state
before retrying.

Human output names ids by 12-hex-character handles: a proposal (or a
candidate or kit content digest) by the first 12 hex of its `sha256:` digest, a
generation by the first 12 hex of its Git OID, and `CLM-`, `RUN-`, `RBR-`,
`AIT-`, `CAP-` and `INB-` ids by their prefix and 12 hex. Every command that
takes the id back resolves the handle as a unique prefix, including `retire`,
`rebind`, `--based-on`, `claim attest` and `prediction` for a Claim, and refuses
an unknown or ambiguous one. `init`, `next`, `get`, the `proposal` commands,
`kit status`, the write verbs, and `runbook run`
take `--full-ids` to print every id and digest whole; `--json` output always
carries them whole. A review's `Candidate:` line stays whole, since `proposal
approve --candidate-digest` compares it exactly, as do cursors and Capture
digests.

Every argument that takes a one-off payload also accepts `-` to read it from
stdin, so a heredoc or a pipe works and nothing lands on disk: `write -`,
`claim-type migrate -`, `prediction propose -`,
`prediction settle --request -`, `query --spec -`, `coverage resolve
--grep-results -`, `coverage resolve --bindings -`, the Procedure and Line input, `--at`,
`--resolution-contract` and `--trigger-event` files, access profiles and
cursors, and `body store -`. One command reads stdin for one argument; a second
`-` is refused. Real artifacts stay files: signed source
bundles, kit and provider lock files, key directories, cited workspace files
and block pages.

## login, deploy and pull

These commands use the Cloud API directly. They ignore daemon options and
workspace bindings. On first login, supply the API origin and organization
with flags or set `CRUXIBLE_CLOUD_API_URL` and `CRUXIBLE_CLOUD_ORG_ID`.

~~~bash
cruxible login --api-url https://api.example.org --org org_example --no-browser
cruxible login --status
cruxible deploy world.json --dry-run
cruxible deploy --from-snapshot inst_example --state-root ./state --at 2 --dry-run
cruxible pull inst_example --at 2 --out world.tar.gz --unpack ./offline
git --git-dir=./offline/instances/inst_example/ledger.git log --oneline main
cruxible login --logout
~~~

Use HTTPS for the Cloud API. HTTP is allowed for loopback testing only.
Login checks that the verification URL has the same origin as the API and
opens a browser only for HTTPS. Open the displayed URL and enter the short
code. With `--json`, instructions
go to stderr and the browser stays closed. Login saves a session per API in
`~/.cruxible/cloud/sessions.json` (mode `0600`). The last login selects the
default API. Logout forgets the local session for the selected API. Deploy
and pull use `CRUXIBLE_CLOUD_API_KEY` first, then
`CRUXIBLE_CLOUD_SESSION_TOKEN`, then the stored session.

Deploy accepts a JSON file or `-` for stdin. Use `--principal` to select a
bound principal. A snapshot creates a world with the original instance ID.
Supply an archive file or a local instance ID. A local export reads
`CRUXIBLE_STATE_ROOT` (default `~/.cruxible`) unless `--state-root` is set.
Archives up to 8 MiB travel inline by default. Larger ones are staged first,
up to 128 MiB. Set `--inline-max-bytes 0` to stage every archive, including
during a dry run.

`cruxible pull` verifies the archive and signed history before writing. Use
`--trust-root FILE` with an independently obtained genesis trust root, or
`--expected-sha256 DIGEST` with the archive SHA-256 (64 hex digits, optionally
prefixed by `sha256:`). Both pins must match if you supply both. An unpinned
pull warns because the exporter supplies the trust root and archive hash.
The default filename is `<instance_id>-gen-<G>.tar.gz`. For pull and local export,
`--at` accepts a generation number, a unique Git OID prefix of at least 12
hex digits, a tagged semantic or generation root, or `head` (the default).
Use an empty directory for `--unpack`. The restored ledger supports offline
inspection. Serving it requires separate custody of the matching daemon
signing key. The archive contains no private keys.

## context

Manage remembered daemon and instance context. `context show` reports the
resolved target, workspace, and the source selected for each target component.
It reports workspace-config attachment separately from daemon host registration;
for local sockets, a mismatch is a typed attachment-disagreement row rather than
silently treating those two notions as equivalent. When a remembered instance
is bound to a different transport than the one resolved, `context show` names
it under `remembered_instance_ignored`. `context connect` stores the socket's
realpath:

~~~text
cruxible context connect [--server-url URL | --server-socket PATH] [--instance-id ID]
cruxible context use [INSTANCE_ID] [--principal ID]
cruxible context show [--json]
cruxible context clear
~~~

The context also remembers which principal's settings the CLI uses on each
instance. `cruxible init` remembers the owner's `cruxible.env` and makes it
active; `cruxible principal add` remembers the new principal's file without
switching to it. The CLI loads the active principal's settings itself (its
principal ID, key and, with daemon auth, its bearer credential), so no shell
sourcing is needed; `context use --principal ID` switches, and `context show`
names the principal and where it came from. A process that sets its own
principal (`--principal-id`, `CRUXIBLE_PRINCIPAL_ID`, `CRUXIBLE_PRINCIPAL_KEY`
or `CRUXIBLE_SERVER_BEARER_TOKEN`) keeps it, so an agent launched with its own
`cruxible.env` works unchanged. A process that names only its principal
(`CRUXIBLE_PRINCIPAL_ID=reviewer cruxible proposal approve ID`) is given that
principal's own remembered key and credential, never another principal's. Settings are remembered for one instance on one
daemon endpoint (URL or socket), and the file must name that endpoint: when a
command targets another daemon, by flag, environment or workspace config, the
CLI loads nothing and acts as no principal, so a credential never reaches a
daemon it was not issued by.

## Previews

Every operation that can change governed state, operational state or anything
outside the daemon takes `--dry-run` (MCP and SDK: `dry_run`). A dry run runs
the change's own checks and evaluation up to the commit and writes nothing
anywhere: no proposal, ref, record, body, credential, registry row, journal
entry or workspace file. It answers in the change's own result shape with a
`would_*` status (`would_propose`, `would_block`, `would_decommission`,
`would_revoke`, `would_publish`, ...), pinned to the coordinate it was
evaluated at: the accepted head for a change to governed state, or, for a
change to operational state (a runtime credential, a host's worktree binding,
a page's block markers), a state digest of exactly the records it changes,
which exists before `init` too.

- A change the server derives across several artifacts previews unless asked
  to commit: `kit add` and `kit remove`. Commit with `--commit`.
- A change that cannot be undone previews unless asked to commit, and commits
  only with the preview's coordinate: `instance decommission`,
  `credential revoke`, `credential rotate`, `ledger set-mirror` and `capture
  erase`. Commit with
  `--commit --at OID`; without `--at` it refuses
  `cruxible.preview.confirmation_required`.
- Everything else commits unless `--dry-run` is given.

At an interactive terminal (standard input and output both a TTY, no
`--json`), a change that previews by default renders its preview and asks
`Commit this change? [y/N]`. Yes commits against the exact coordinate the
preview answered with, exactly as `--commit --at OID` would, so it refuses
`cruxible.preview.state_moved` if that state moved in between; no commits
nothing and prints the `--commit --at OID` to run later. `--yes` (on every
command that takes `--dry-run|--commit`) commits the preview without asking,
on a terminal or not; it refuses with `--json` or `--dry-run`, and beside
`--commit`, which already commits, it changes nothing.
Off a terminal, and with `--json`, nothing asks: the preview prints the
`--commit --at OID` hint as before.

`--at OID` pins any commit to a preview: if that state moved since, the
commit refuses `cruxible.preview.state_moved` and changes nothing; preview
again. The pin is checked where the change commits, under the lock its write
holds, so state that moves after the first check is still refused. The write
verbs (`set`, `retire`, `write`) take `--dry-run` and `--at` the same way,
where `--at` pins each changed slot.

A preview opens its instance behind the same guards. If opening it would first
repair derived files a crash left behind, the preview refuses
`cruxible.preview.recovery_pending` instead of writing them; an ordinary read
(`cruxible orient`) reopens it, and the preview then runs.

Which operations preview follows one principle: an operation previews when its effect is derived -- computed by the server
from more than its input -- or when it cannot be undone or reaches outside the
daemon and its effect is not already shown to the caller. An operation whose
full effect is determined by its input and that writes nothing when refused is
exempt. By that principle these are exempt:

- `claim attest`: the statement the caller signs is the whole effect, and a
  refused attestation writes nothing;
- `body store`: an inert content-addressed put whose effect is its input;
- `proposal approve`: records the caller's signed approval of an evaluation
  already shown by `get PROPOSAL_ID`, and activates a candidate it completes
  (the `proposal activate` effect below);
- `proposal activate`: its preview is the proposal's evaluation, already
  shown; the commit-time `at` check covers the head moving under it;
- `floor delivery on|off`: its effect is its input;
- floor deliver-now: its result is fully determined by the accepted head (the
  floor is a pure function of the accepted coordinate), it is idempotent, and
  it writes only the derived, regenerable `.cruxible/floor`.

Also exempt:

- the exhaust paths -- `prediction settle`, `prediction propose`, `procedure run` and
  `procedure measure`, and `line dispatch` and `line run` -- append
  observations to the instance's exhaust; there is no dry run of an execution
  (`line evaluate --dry-run` is an eligibility read, not a dry run of
  dispatch);
- client-local writes -- `context connect`, `context use`, `context clear`,
  `kit build` and `kit pull` -- change only the caller's own configuration or
  output files;
- `init` (genesis) and `server stop` / `server restart`, which have no
  coordinate to preview against.

`provider install --dry-run` is narrower: it validates and writes nothing, but it does not prepare the package, check deployment
readiness or (for a package not yet prepared) evaluate its registration. Its
outcome says so: `preview_scope: validation_only` and `not_run` naming those
steps, with the coordinate it evaluated at.

## credential

A credential is a daemon bearer token; a principal is a governed signing key
in the instance's ledger. [Principals and
credentials](concepts.md#who-acts) explains the difference.
With auth on, each credential is bound to one principal; revoking a principal
revokes its credentials, and rotating a credential never changes the
principal.

Manage runtime bearer credentials:

~~~text
cruxible credential claim-bootstrap [--secret-file PATH] [--dry-run|--commit] [--at OID] [--json]
cruxible credential mint --principal-id ID --mode TIER [--key-dir DIR] [--label TEXT]
  [--dry-run|--commit] [--at OID] [--json]
cruxible credential list [--json]
cruxible credential rotate CREDENTIAL_ID [--key-dir DIR] [--dry-run|--commit] [--at OID] [--json]
cruxible credential revoke CREDENTIAL_ID [--dry-run|--commit] [--at OID] [--json]
cruxible credential recover-admin [--state-root DIR] [--instance-id ID] [--label TEXT]
  [--dry-run|--commit] [--at OID] [--json]
~~~

The bootstrap secret is claimable once per host: each host on a daemon claims
its own first ADMIN credential with it, and no host claims twice
(`runtime_bootstrap.secret_already_claimed`). Revoking or rotating a credential
cannot be undone, so both preview first; see [Previews](#previews).

`recover-admin` is local-only: it opens the state root's credentials DB
directly with the daemon stopped. It ignores a remembered CLI context and
refuses only a transport chosen for that invocation (`--server-url`,
`--server-socket` or their env vars). When the DB holds several instances and
exactly one has a directory under `<state-root>/instances`, that instance is the
target; otherwise pass `--instance-id`.

These credentials authorize transport operations. Each one acts as exactly one
Cruxible principal, stored with the credential; the label is a description and
never decides who acts. `credential mint` refuses unless that principal is
registered and active (`cruxible.identity.principal_absent` /
`principal_revoked`) and ordinary (a recovery principal never holds one:
`runtime_credential.principal_not_ordinary`), and it needs the principal's own authority, not just an
admin credential: either the request already acts as that principal, or
`--key-dir` signs the principal's single-use consent with its registered key
(`runtime_credential.principal_authority_required`,
`principal_proof_invalid`, `principal_proof_replayed`). On a daemon with auth
off, where a bearer credential authenticates nothing, minting is refused
(`runtime_credential.auth_off`, repair: `cruxible server start --auth`) and
nothing is stored, so the state root is never silently latched into requiring
auth. Revoking a principal
revokes every credential that acts as it: the next request with one is refused
with `cruxible.identity.principal_revoked` and the rows are marked revoked.
Rotation keeps the principal, tier and label, so rotating a bound credential
needs the same authority minting it would: the request acts as that principal,
or `credential rotate --key-dir DIR` signs its consent. With `--key-dir`, the
replacement token is written into DIR's `cruxible.env` only when that file holds
the token being rotated (compare-and-write); a file holding another credential's
token, or none, refuses before anything is revoked, naming the file. Any admin
may revoke a credential, but never receives a replacement for someone else's
principal.

The bootstrap claim and `recover-admin` mint unbound operator credentials: they
carry transport authority (host, init, credentials, daemon lifecycle) but act as
no principal, so they cannot author or perform any other instance write --
body store, ledger mirror binding and publication
included (`cruxible.identity.credential_unbound`).
`cruxible init` under such a credential designates the owner it names.
Credentials minted before credentials named a principal are migrated as
unbound, never rebound from their label; repair each by minting a bound one with
`cruxible credential mint --principal-id ID --key-dir DIR --mode TIER`, then
revoking the old one.

`credential mint --mode` picks a cumulative tier. `read_only` reads only.
`governed_write` also proposes and authors, but cannot submit approvals or
activate. `graph_write` also submits approvals and activates. `admin` also
performs operator actions: credentials, host and init, principal changes,
compiler upgrades, provider installs, ledger mirrors, and daemon stop/restart. A
permission refusal names the tier it needs and what that tier allows.

## server

~~~text
cruxible server start [--state-root DIR] [--socket PATH | --host HOST --port PORT] [--auth]
  [--capability-ceiling TIER] [--bootstrap-secret-file PATH]
cruxible server install-service [--state-root DIR] [--socket PATH | --host HOST --port PORT]
  [--capability-ceiling TIER] [--auth|--no-auth] [--print] [--replace]
cruxible server status [--state-root DIR] [--json]
cruxible server restart [--no-wait] [--timeout SECONDS] [--state-root DIR] [--json]
cruxible server stop [--timeout SECONDS] [--state-root DIR] [--json]
~~~

server start is the long-running daemon process and does not connect to an
existing server. `--capability-ceiling` (default `CRUXIBLE_MODE`, else
`admin`) fixes the highest tier any request may reach on this daemon; no
bearer credential can exceed it. A client may also send its own ceiling with a
request (the `X-Cruxible-Effective-Permission-Mode` header; the MCP server
sends its `CRUXIBLE_MODE` cap this way): the daemon serves the request at the
lower of that ceiling and the request's own authority (the credential's tier,
or the daemon's ceiling on an auth-off request), so it can only lower a
request, never raise it; a malformed value refuses. Every tier check applies
the lowered tier, including activation inside a write, `kit add`, `kit remove`
and `provider move` (which stay proposed below `graph_write`), and a Line
enabled under a client ceiling keeps that ceiling for its later automatic runs.

Auth depends on the transport. A Unix-socket daemon defaults to auth off and
prints one line saying so when it starts: every process that can reach its
owner-only socket directory already runs as your OS user, and bearer tokens
would protect nothing from a process that can read the token files anyway. A
TCP daemon, loopback included, refuses to start without auth
(`cruxible.server.tcp_requires_auth`), because any local user or network peer
that can reach the port could otherwise act as any principal. `--auth` is the
explicit opt-in on either transport; `CRUXIBLE_SERVER_AUTH=true` is its
environment form. Once a state root has run with auth it refuses to start
without it (`cruxible.server.auth_latched`).

With auth on, the daemon's runtime bootstrap secret (its unscoped operator
credential) is never printed to stdout, stderr or the request log. Once the
daemon holds the state-root lock it writes the secret owner-only (0600) to
`<state-root>/daemon/bootstrap-secret`, and prints only that path. An in-place
restart keeps the same secret. `server status`, `server restart` and
`server stop` use that file by default when no `CRUXIBLE_SERVER_BEARER_TOKEN` is
set, so a local restart needs no credential typed in; for a daemon started with
`--state-root DIR`, pass the same `--state-root DIR` (the default is
`CRUXIBLE_STATE_ROOT`, else `~/.cruxible`). The secret is never sent:
each such request carries a MAC keyed by the secret over its method, path,
body digest, a fresh nonce, a timestamp and the daemon's unpredictable boot id
(read from the live lock record), and the daemon accepts it only if the boot id
is its own current process image's, the MAC verifies under its own secret, the
timestamp is within 60 seconds of its clock, and the nonce is new
(`runtime_bootstrap.operator_mac_boot_changed`, `operator_mac_invalid`,
`operator_mac_stale`, `operator_mac_replayed`). A request captured before an
in-place restart therefore cannot be replayed after it. Only `server status`, `restart`
and `stop` accept a signed request. As defense in depth the secret is read only
while a live daemon holds the state-root lock and the lock records exactly the
transport the command is about to use (the socket path, or the bound host and
port as written: `localhost`, `127.0.0.1` and `::1` are different endpoints,
since IPv4 and IPv6 loopback can host different listeners on one port). A relay
or a process that took over the endpoint receives nothing it can reuse. An
explicit `CRUXIBLE_SERVER_BEARER_TOKEN` is sent as a bearer token, as before. `--bootstrap-secret-file PATH` also writes a 0600 copy to
PATH; it needs auth and is refused on an auth-off start, which removes any stale
state-root copy. With `--socket`, the socket is bound with mode 0600;
a missing socket directory is created 0700; a socket directory that is not
yours and owner-only, or an ancestor another user could use to replace it, is
refused at startup. State defaults to `~/.cruxible`; `--state-root` overrides
`CRUXIBLE_STATE_ROOT`. The obsolete `CRUXIBLE_SERVER_STATE_DIR` name is
refused.

`server start` takes an exclusive lock on `<state-root>/daemon/lock` before it
opens any store, so a second daemon over the same state root refuses with a
typed `cruxible.server.state_root_locked` error naming the holder's pid and
transport rather than sharing its SQLite files and ledger. The lock is an
`flock`, so the kernel frees it however the holder died and a stale file from a
killed daemon never blocks the next start.

`server stop` is the way to stop a daemon: it asks the running daemon over the
configured transport (the root options go before the group, as in
`cruxible --server-socket PATH server stop`, or set `CRUXIBLE_SERVER_SOCKET`;
`--socket` is a `server start` option) to shut down gracefully, then waits for the release and
says what it actually observed. Reaching for `kill` or a terminal multiplexer's
quit instead kills the launching shell and orphans the daemon, which is how one
state root ends up served by several live processes.

The release is observed, never assumed. The daemon must stop answering over the
configured transport; when its state root is a directory on the machine running
the command, its `flock` must also be free. `--timeout` (default 30s) bounds
that wait. The command exits NON-ZERO with the typed
`cruxible.server.stop_not_confirmed` when the root was not released, so
`cruxible server stop && cruxible server start` cannot walk into the lock
refusal the stop existed to clear. A stopped socket daemon removes its socket
file. `server restart` waits until the probe answers from the NEW process
image (a different `boot_id` on `/version`), not the image it replaced. Each
probe is bounded by the time left in `--timeout` (at most 5 seconds a probe),
and a wait that runs out names the probe that got no answer and exits non-zero;
`--no-wait` returns once the restart is requested. Against a daemon bound to TCP on another
host, the state root is not a path this machine has: the command then prints
`Stop requested; lock release not observable from this client.` and exits zero
rather than claiming a release it cannot see. `--json` reports the same two
observations as `daemon_exited` and `state_root_released` (`null` when the lock
is not observable from here).

A daemon answers nothing until every instance has opened, and a start can run
slow steps first: rebuilding a missing head projection
(`projection_rebuild`), evicting projection pieces past retention
(`projection_eviction`, with candidates, evicted and freed bytes), compacting a
loose ledger (`ledger_compaction`, with loose objects before and after); and,
on the `next` worker's first pass once serving, building the next facts from
nothing (`next_facts_build`). The whole start is `daemon_start`. Each logs
`startup_step_started` and `startup_step_finished` (or `startup_step_failed`)
with its counts, `elapsed_s` and the daemon's `boot_id` to the daemon log
(`STATE_ROOT/daemon/logs/server.log`, or `CRUXIBLE_SERVER_LOG_PATH`); a step
with nothing to do logs nothing. A foreground `server start` prints them to
stderr. When the daemon's log is on this machine, `server restart` prints the
new image's lines while it waits, each line restarts `--timeout`, and a wait
that runs out inside a step says the daemon is still starting, not hung.
`server status` against a daemon that holds its state root but cannot answer
yet names the step it is on instead of only failing to connect.

`server install-service` renders a per-user launchd agent on macOS or systemd
user unit on Linux. It records the resolved `cruxible` executable and explicit
state-root, transport, capability-ceiling, and auth settings under the daemon
state root; a later `--print` with that state root revalidates and renders the
record without writing. Installation refuses an existing unit unless
`--replace`, then enables and starts the service so it starts at login and
restarts on failure (`RunAtLoad=true` and `KeepAlive.SuccessfulExit=false` on
macOS; `WantedBy=default.target` and `Restart=on-failure` on Linux). A clean
`cruxible server stop` stays stopped until started again. Auth defaults to the
state root's durable auth latch;
an explicit `--auth`/`--no-auth` disagreement is refused, and a TCP service
without auth is refused (`service_install.tcp_requires_auth`). Service files contain
no bearer or bootstrap secret, and auth-on installation requires an active
durable runtime credential first. The rendered units run the daemon at normal
priority: the launchd agent sets `ProcessType` to `Interactive` (left unset,
launchd throttles the job's CPU and I/O), and the systemd unit sets `Nice=0`.

Run the daemon at normal priority however it is started. Agents wait on its
answers, and a niced daemon on a busy host turns a seconds-long floor export
into a minute-long one. zsh starts `&` background jobs at nice 5 (its
`BG_NICE` option, on by default), so `cruxible server start ... &` from an
interactive zsh runs niced; prefer the installed service, or run
`setopt NO_BG_NICE` first. `ps -o pid,ni,rss,command -p <pid>` shows the
daemon's nice value (`NI`) and resident set (`RSS`, in KiB).

Give the daemon enough memory to keep its working set resident. A floor
export holds several hundred MB per instance at its peak (about 640 MB on a
state of about 3,000 Claims). When the daemon's resident set is far below
that and the host is swapping, the first request after idle pages the heap
back in, and full garbage collections over that heap (from a quarter of a
second to several seconds each on such a state) run at swap speed. Free
memory on the host, or move the daemon to a host with headroom; the daemon
has no memory or garbage-collection settings to tune.

Every request line in `<state-root>/daemon/logs/server.log` carries
`duration_ms`, the wall time from the request's arrival to its log line, so a
slow request can be attributed to its route. Route handlers run in the
daemon's threadpool, so one slow request does not hold up the others.

Each write, propose, settle and activation also logs one `write_phases` line
with `total_ms` and the time spent in each phase: `plan_ms`, `lower_ms`,
`evaluate_ms`, `admission_ms`, `settlement_ms`, `projection_ms`,
`publish_ms`, `post_accept_ms` and `git_ms` (Git subprocesses), with
`other_ms` for the rest. Phases are timed exclusively (an evaluation inside
admission counts once, as evaluation), and a write that proposes and
activates logs one line, as `write`. Work the daemon does after responding
(review refs, the floor, `next`) is not in the line.

`server status` answers an instance-scoped credential with its own host and
identity (`"scope": "instance"`) instead of refusing; the daemon-wide view below
needs the bootstrap secret. `server status` lists the daemon's exact current
compiler coordinate and each
governed host as `uninitialized`, `writable`, `reseed_required`, or
`decommissioned`, retaining a typed reason for malformed, retired or
decommissioned state. Its `Instances` count is the number
of governed daemon hosts shown, excluding unrelated local registry entries.
`server status` also lists the daemon's consumers on every instance it holds
open: each enabled Line and each built-in worker, as `running`, `stalled`,
`lagging`, `stopped`, or `disabled`. The built-in `next` worker runs on every
instance by default. It maintains each
Claim's facts and next's Claim rows, cited evidence availability and
prediction windows under one health entry, with independent cursors for each
part. Its facts part keeps each Claim's verdict, resolution status,
visibility, lineage and citations, and next's Claim rows per key (a Claim's
attestation threshold, a (predicate, qualifier, Subject) slot, a Claim's
new-capture door, a dependent's stale inputs), from what changed: an accepted
generation's member paths, attestation door events, body-store landings and
re-observations reach only the Claims and keys that read them. Each fact and
key holds on its own evaluation-time interval; one `next.expire` deadline,
armed at the earliest end, refreshes exactly what ended. A `next` read is a
point-in-time snapshot: it records once where the accepted coordinate, the
attestation door head, the re-observation journal and the body-store landing
log stand (at the coordinate or attestation head the request names, else where
they stand now) and answers as of exactly those positions. It serves these
rows, its workspace citation rows, its projection checks' Claim statuses and
`orient`'s Claim counts from the worker's state at them; when the worker has
not yet followed a change or a bound up to them, the read derives just that in
memory and never writes the worker's state. Writes that land while it runs are
simply not in that answer: a read never retries, waits or refuses because of
them. Whether a Capture's body is present is the landing log's answer at the
read's position (landed at or before it, and not recorded damaged since),
never a look at the file; a body's bytes are read, and hash-checked, only when
a row needs them. A body deleted or rewritten out of band therefore reads as
present until the evidence sweep (or a read that hashed it) records the
damage in the landing log; reads at later positions answer it absent, and a
repair is recorded the same way. A request that
names a coordinate or attestation head reads there, independently of each
other, as does `orient` at the coordinate it selected; once the worker has
moved past such a head, the read folds there instead. A refusal answers as the
full fold does: its first failure, following the fold's own order, including
door observations interleaved across Claims. A read while the worker is
disabled, not yet run or its state from another format folds every Claim at
its recorded positions. A page cursor whose first page was read at
the live accepted and door heads is refused once either head moves; this
holds as well when those exact current heads were supplied explicitly. A body
rewritten in place or deleted outside Cruxible, which no log records, reaches
the Claims that read it at the next daily `evidence.sweep`, which compares the
file identity of every body a fact consulted and records missing or corrupt
evidence as findings. The worker
rebuilds only on first start, a new derivation format or compiler, when its
cursors no longer name positions in those logs, or on
`cruxible instance rebuild-next`. Its evidence part re-hashes the Captures live Claims cite whenever a generation
cites one, and sweeps them all on a daily `evidence.sweep` trigger event.
Retention is evaluated at the generation or trigger event's recorded instant. A missing or corrupt Capture envelope, a
corrupt body, or a missing body its contract still requires to be retained is a
finding. A body whose contract lets it go (`optional` or `never_materialize`
retention, or a `required_for_duration` window that has passed) is not.
Its prediction part binds
each accepted ResolutionContract's observation window: a fixed window when the
contract is accepted, and an event window once per landed Capture its selector
matches, each its own contract instance. On first start it reads every live
contract and every retained matching Capture. It reads each bound window's
resolution journal initially and whenever a settlement or overturn lands there.
It stores whether an answer exists; reads decide whether an unanswered window
has closed at the request's evaluation time. Unbindable anchors are retried on
`prediction.anchor_retry` events (hourly by default), and an anchor whose
payload body is missing is retried when a new landing stores those same bytes. A retired or revised contract withdraws its
windows. `CRUXIBLE_DISABLED_CONSUMERS=next` turns off the whole findings worker.
Unknown names, including the former `evidence` and `prediction` names, refuse
the setting. Enabled Lines remain a separate governed consumer.
`server status` also renders `Provider lane:` and, when degraded,
`Provider lane reason:`. Provider-lane degradation never prevents the daemon's
non-Provider surfaces from starting, so these lines are the operator's recovery
signal rather than a daemon-startup failure. When transient process-table reads
fail without degrading the lane, `Provider lane detail:` reports the bounded
observation-diagnostic count, retained ring occupancy, and last typed message;
JSON clients read the same text in `provider_lane.detail`. The lane's
`isolated_executors` field lists the backend ids of the isolated Provider
executors this daemon discovered at start, sorted; it is empty in core, which
ships none. A daemon that could not load an executor an installed distribution
advertises does not start at all, so an empty list means nothing advertised
itself, never that something advertised itself and failed.

The lane has one environment precondition: a private directory short enough for
its control sockets (a Unix socket path holds at most 103 bytes). The daemon
uses `<state-root>/c` when that fits and otherwise a private namespace under
`XDG_RUNTIME_DIR` (Linux) or `TMPDIR` (macOS). With a long state root and that
variable unset, as in many containers, cron jobs and ssh sessions, the lane is
`unavailable` with code `provider_runtime_directory_unavailable`. `server start`
prints a `Warning:` line naming the cause and the repair, then serves everything
that needs no installed Provider code; `server status` keeps reporting it. Kit
add, provider install and Procedure and Line runs that need the lane refuse
with the same code, cause and repair, as an operator-environment refusal (HTTP
503; an `operational_failed` run). The cause gives the byte counts: how much
shorter a `--state-root` must be, and the longest runtime directory the namespace
fits under (57 bytes, since the namespace and a socket name take 46), with a
concrete example (`TMPDIR=$(getconf DARWIN_USER_TEMP_DIR)` on macOS,
`XDG_RUNTIME_DIR=/run/user/$UID` on Linux). A directory over that budget is
refused before anything is created under it. Repair: set `XDG_RUNTIME_DIR` or
`TMPDIR` to a short private directory owned by the daemon user (mode 0700) and
restart the daemon, or restart it with a shorter `--state-root`.

### Provider runtime operational configuration

The local operator may write `<state-root>/daemon/provider-runtime.json` while
the daemon is stopped. This file is daemon-local operational configuration, not
governed state; agents and Provider children never write it. Its closed v1 shape
has tag `cruxible-provider-runtime-operational-config-v1` and these entries:

| Entry | Default | Purpose |
|---|---:|---|
| `lease_acquisition_timeout_seconds` | `5.0` | Child lease/echo acquisition deadline. |
| `lease_recovery_timeout_seconds` | `5.0` | Per-record process-fence recovery deadline. |
| `recovery_aggregate_timeout_seconds` | `30.0` | Aggregate deadline for one recovery scan; later records remain for the next scan. |
| `rearm_backoff_seconds` | `5.0` | Minimum delay before another lazy recovery attempt; calls inside the window refuse immediately with the retained reason. |
| `secret_writer_join_timeout_seconds` | `5.0` | Secret-pipe writer join deadline. |
| `stdin_writer_join_timeout_seconds` | `5.0` | Provider-input writer join deadline. |
| `descendant_tracker_join_timeout_seconds` | `5.0` | Descendant-observer join deadline. |
| `descendant_tracker_poll_interval_seconds` | `0.1` | Cross-session descendant observation interval while a child is alive; each poll reads the host process table, so shorter intervals trade CPU and process-spawn cost for a smaller best-effort observation window. Transient failures appear as bounded observation diagnostics in Provider-lane detail. |
| `process_group_termination_timeout_seconds` | `5.0` | Child group termination and verification deadline. |
| `deployments` | `[]` | Digest-keyed local Provider deployment records. |
| `provider_repository` | `null` | Operator-configured provider repository used by `provider list` and name-based installs. |
| `provider_index_urls` | `[]` | Explicit allowed package indexes and download origins, in lookup order. Without these, an install by name and a transferred wheel resolve from PyPI, and a repository install must supply locked dependency wheels. |
| `isolated_resources` | `null` | Optional hosted CAS resource profile. The default requests 1 vCPU, 512 MiB of memory, 1024 MiB of disk, 30 seconds, 1 MiB of output and 64 MiB of transfer. Unsupported requests refuse before preparation. |
| `allowed_provider_builds` | `null` | Optional daemon-wide provider-build allowlist of exact `{package, version, wheel_sha256, lock_sha256}` entries. The single-tenant default (`null`) allows local packages. Hosted mode requires an exact entry. With a list (including `[]`), install, kit reuse, and local runtime bind refuse unlisted packages. Hosted CAS builds always require an isolated executor. |
| `workspace_allowed_roots` | `[]` | Canonical absolute roots that widen `workspace.file` beyond an attached workspace; these are daemon-local authority and never come from an environment variable. The daemon state root, its trust, custody, Provider-secret, and instance substrate stay refused inside any allowed root. |
| `upload_root` | `null` | A daemon-owned directory where evidence uploads are staged; it must not overlap the state, registry, instance or trust directories. Unset, uploads are refused as not configured. |
| `upload_max_bytes` | `16777216` | The largest file one evidence upload may carry (at most 1 GiB). |
| `upload_session_seconds` | `3600.0` | How long an upload session stays open before it expires. |
| `upload_max_open_sessions` | `8` | Open upload sessions one instance may hold at once. |

Unknown entries, non-positive timing values, malformed JSON, unsafe deployment
paths, and an unreadable file degrade only the Provider lane with a typed cause.
Provider installation uses the first-party `cruxible-provider-runtime` toolchain, which
the `cruxible` package installs as a dependency, and needs `uv` in the daemon
environment. Installed providers run in supervised child
processes; the one exception is `workspace.file`, which is built into core (see
[init](#init)) and runs inside the daemon with no provider install. It needs no
deployment and keeps running while this lane is degraded. Its receipts carry
`fence_scope: in_process` and egress observer `core.in-process`; a daemon crash
during one is closed at the next startup as `provider_in_process_interrupted`.
An exhausted aggregate recovery scan reports untouched records as
`not_attempted`; a later lazy re-arm resumes from the retained records after the
configured backoff. A lazy re-arm also retries exactly the construction stages
that failed. Repairing the named filesystem cause therefore restores the cached
operator without a restart when re-initialization succeeds; restart the daemon
only when the repaired stage continues to fail re-initialization.

As a last-resort process-fence repair, stop the daemon, independently prove the
recorded process group and descendants are no longer live, and remove only the
exact stale JSON record under `<state-root>/daemon/provider-process-leases/`.
Removing a record while its process may still be live abandons the recovery
identity and is unsafe; prefer repairing the typed cause and allowing re-arm.

### Internal triggers

The daemon's internal schedules are governed Trigger artifacts
(`triggers/<name>.json`) aimed at an internal action, not daemon-local
configuration. Internal actions are registered in code (`evidence.sweep`,
`prediction.anchor_retry`, `floor.refresh`); a Trigger aimed
at one takes a
`cadence`, `cron`, or `generation_accepted` schedule. Capture-landing and
window-close schedules for internal actions are
not supported yet (`cruxible.trigger.schedule_unsupported_for_action`), and an
action name that is not registered is refused at acceptance
(`cruxible.trigger.action_unknown`). A new
instance is initialized with `evidence-sweep` (daily),
`prediction-anchor-retry` (hourly) and `floor-refresh` (on accepted
generations); change a schedule, add a Trigger, or retire one through an
ordinary proposal. Curation is not served in this release: authoring a
Trigger, a Runbook step or an `action run` of `curation.detect` refuses
(`cruxible.authoring.action_not_served`). Internal-action Triggers need no
enablement. `cruxible next` reports unscheduled findings actions, and an
unscheduled floor action when workspace delivery is enabled.

No Trigger fires retroactively. A timer fires each of its instants once, all of
them after the acceptance of its Trigger version: a new cadence first fires one
interval after its acceptance (never on sight), a cron schedule at its first
calendar instant after acceptance, and a changed schedule starts again from the
successor's acceptance. Instants that pass while no daemon is running are
skipped when it restarts, never fired late as a catch-up; a retired Trigger
stops. Fires, which record the Trigger and the action, and pending one-shot
deadlines are retained under each instance's `exhaust/triggers.sqlite3`; this
append-only event log is not disposable worker state. Workers follow fires by
action and resume from its sequences.

A `generation_accepted` schedule has no fields or predicate. It fires once at
latest head when accepted generations advance; a burst coalesces. It skips
accepts before the Trigger version's acceptance and before listening starts,
including accepts made while the daemon was stopped. Lines use the same target
input law, so a Line needing a Capture event refuses this schedule.

New instances seed the ordinary governed `floor-refresh` Trigger with schedule
`generation_accepted` and action `floor.refresh`. Edit or retire it through the
usual Trigger authoring flow; existing instances are unchanged.

`floor.refresh` warms the floor index on every daemon. Workspace delivery is
on by default for an attached workspace. Use `workspace attach --no-floor-delivery`
or `cruxible floor delivery off` through the local Unix socket
to opt out; `on` enables delivery again. Detaching clears it, and a later attachment
defaults on again. Host inspection and daemon status label it "on (default)" or
"off (opted out)". With delivery
on, the daemon is the floor's only writer: it writes only `.cruxible/floor`,
and a `floor export` over the local socket asks it to deliver immediately, while
one over TCP refuses rather than write a second copy (the registration route
answers `delivers_here` for the caller's workspace root without echoing the
daemon's path). Workspaces the daemon does not deliver to (a remote daemon,
or delivery off) pull the floor with `floor export`, MCP
`cruxible_floor_export mode=write`, or SDK `cx.refresh_workspace()`. Both writers create `.cruxible/floor/.gitignore` containing
`*`, which ignores the entire floor, including itself, in Git. It is local metadata
outside the accepted floor manifest and survives delta applies and full repairs.
A failed apply stalls the floor consumer with `cruxible floor export` as its
repair; automatic retries wait for a changed head or workspace registration.

### Proposal receive operational configuration

`<state-root>/daemon/proposal-receive.json` is another daemon-local operational
file, tag `cruxible-proposal-receive-operational-config-v1`, with one entry:

| Entry | Default | Purpose |
|---|---:|---|
| `max_changed_members` | `5000` | How many changed members one submission may carry. An ADMISSION ceiling on receive, never a product ceiling on authoring: one intent is one changeset and may carry any mix of members. Derivative cards are not counted. |

An absent file is the default. A file that exists and cannot be read as this
shape refuses loudly rather than silently restoring the default bound.

The admitted limits a caller reads back carry two further numbers, which are
ADVERTISEMENTS rather than receive gates: `max_change_set_record_bytes`
(`67108864`, the per-blob ceiling the ledger's own record of a change set is
written under) and `change_set_record_bytes_per_member` (`11264`, the largest
measured cost of one ENTRY in that record, over every member kind). Their
quotient -- 5,957 record entries at the defaults -- is the largest change set
that can be settled, and `max_changed_members` is 5,000, so the member budget a
caller is told is the member budget that settles: 5,000 entries project to
56,320,000 bytes, about 53.7 MiB, under the ceiling. They were two different
numbers until the ledger's per-blob read ceiling rose from 4 MiB to 64 MiB, and
the disagreement arrived at activation, after the compile had been paid for.

The same raise lifts a ceiling on evidence: receive admits a single member of up
to 8 MiB, and a captured source over 4 MiB used to be admissible and then
unreadable, so a source that size may now back a Claim. Operators who mirror a
ledger to GitHub should note that GitHub warns on any pushed file over 50 MB and
rejects one over 100 MB, so a change-set record approaching the new ceiling can
trip that warning on a mirrored remote even though the daemon accepts it. That
is a deployment concern rather than a second product ceiling.

The record holds one entry per changed PATH, not one per authored member, and
two member kinds lower to more than one: a ClaimType succession writes the
successor plus an entry per dependent it dispositions, and a Claim retirement
writes the retired Claim plus its live closure. So 5,957 is the largest set of
1:1 members the record can hold, `max_changed_members` sits under it, and a set
carrying either of those kinds settles at however many entries it lowers to. An intent over the bound is refused at
preflight, typed `cruxible.authoring.change_set_record_too_large`, naming the
entry count that fits: on the projected count before anything is lowered when
that already exceeds the bound, and on the exact lowered count -- still before
the compile -- when it does not.

## mcp

```text
cruxible mcp [--env-file PATH]
```

Serves the MCP tools over stdio. It is the same server as the `cruxible-mcp`
script and reads the same environment (see [MCP tools](mcp-tools.md)); it exists
so launchers that run a package by its own name, such as `uvx cruxible mcp`,
reach the server. `--env-file PATH` (also accepted before `mcp`, on
`cruxible-mcp`, or via `CRUXIBLE_ENV_FILE`) loads allowlisted `CRUXIBLE_*`
settings from a file such as `DIR/cruxible.env` before startup without copying
bearer tokens into client JSON. Other root options and remembered CLI context do
not configure it. Every tool runs on a daemon: with no transport configured, the
server reuses the local daemon on `~/.cruxible/run/daemon.sock` or starts one
(see [MCP tools](mcp-tools.md#the-daemon)). It logs warnings and errors on
stderr; `FASTMCP_LOG_LEVEL` (`DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`)
picks another level, and `CRUXIBLE_DEBUG` set to anything turns on `INFO`, which
logs each daemon request and tool call.

## skills

```text
cruxible skills list [--json]
cruxible skills install [NAME]... [--agents|--claude|--dir DIR] [--force]
  [--dry-run] [--json]
```

Lists and installs the five agent skills bundled in the installed `cruxible`
package (`survey`, `create-state`, `automate-state`, `adopt-kit`,
`review-state`, each with its `references/`). They are the same files
`npx skills add cruxible-ai/cruxible` installs, read from the wheel: no Node,
no network, no daemon, and always the version of this CLI.

`install` copies each named skill (all five by default) to
`.agents/skills/<name>/` under the current directory, to `.claude/skills/<name>/`
with `--claude`, or to `DIR/<name>/` with `--dir`. A folder that already holds
the same files is reported `unchanged`. A folder with other content is
`skipped` and the command exits 1, unless `--force` replaces the folder whole,
so no file of another release survives. `--dry-run` reports the outcomes and
writes nothing. `--json` prints the package version, the target directory, the
bundled offline Markdown docs directory (`docs_dir`), the Python SDK reference
path (`sdk_doc`), and each skill's path, outcome and digest (`sha256:` over
every file's path and digest). Human output also prints `docs: <path>` and
`sdk doc: <path>` for local `rg`/`grep`. Like `mcp`, it reads no root options
or remembered context.

## hook

```text
cruxible hook session-start [--dir DIR] [--timeout SECONDS] [--quiet-when-clean]
                            [--format text|gemini|antigravity|cursor|copilot|cline]
cruxible hook check [--directory DIR] [--cursor-file PATH] [--timeout SECONDS]
                    [--format text|gemini|antigravity|cursor|copilot|cline] [--json]
cruxible hook install [--harness claude|codex|gemini|antigravity] [--active]
                      [--settings PATH] [--command TEXT] [--print] [--json]
```

`session-start` is a coding-agent `SessionStart` hook. It reads `next` for the
instance the folder (or `DIR`, or `cwd`/`workspacePaths`/`workspaceRoots` from
stdin JSON when using a non-text `--format`) is attached to, through a daemon
that already answers (the binding's transport, the environment or remembered
context, else the default socket). When the queue holds drifted citations
(`citation_drifted`), stale dependencies (`claim_dependency_stale`), unread
inbox items (`line_inbox_unread`, counted by item) or proposals awaiting review
(`proposal_awaiting_approval`, `proposal_awaiting_activation`), it prints a
three to five line attention summary. Counts come from one page of 200 rows; a
longer queue shows them with `+`. It reads as the principal a session there
acts as (`CRUXIBLE_PRINCIPAL_ID`, else the remembered principal for the
instance, else the folder identity record), so an author is not told about a
proposal only a reviewer can approve. When the queue holds none of those, it
reads `orient` and prints one quiet orientation line naming the attached
instance, accepted claim count, and live Subject kinds so a new session knows
Cruxible tracks this workspace; pass `--quiet-when-clean` to print nothing on a
clean queue. `--format` wraps the message (or emits a harness-valid empty JSON
no-op when silent, offline, or timed out) for harnesses that require structured
JSON on stdout (`gemini`, `antigravity`, `cursor`, `copilot`, or `cline`);
`text` (the default) prints raw text for Claude Code and Codex CLI and prints
nothing when silent. It always exits 0 when no workspace is attached, when no
daemon answers, on any error, or when the read takes longer than `--timeout`
(default 8 seconds). It never starts a daemon and never writes. Like `skills`,
it reads no root options; `CRUXIBLE_ENV_FILE` is honored.

`install` adds `cruxible hook session-start` (or `--command`) to a coding-agent
harness settings file, keeping every other setting and hook:

- `--harness claude` (default): `.claude/settings.json` (`SessionStart`, plus `UserPromptSubmit` with `--active`).
- `--harness codex`: `.codex/hooks.json` (`SessionStart`, plus `UserPromptSubmit` with `--active`; approve project hooks once via `/hooks` in Codex).
- `--harness gemini`: `.gemini/settings.json` (`SessionStart`, plus `BeforeAgent` with `--active`, using `--format gemini` and `timeout: 15000` ms).
- `--harness antigravity`: `.agents/hooks.json` under the `"cruxible"` key (`SessionStart`, plus `PreInvocation` with `--active`, using `--format antigravity`).

Pass `--settings` to target another file path. A file that already runs the
command is left unchanged; a file that is not a JSON object is refused, never
overwritten. `--print` prints the harness JSON snippet and writes nothing.

With `--active`, installation also registers `cruxible hook check` (with
`--format` when required by the harness). The first check saves the current
cursor silently under `~/.cruxible/hook-cursors/` for this instance and
workspace. Later checks report new events once, or stay silent (or emit the
harness's empty JSON no-op under `--format`) when nothing changed, on errors,
or on timeout (default 5 seconds). Under `--format antigravity`, `check` reads
stdin JSON and exits silently when `invocationNum > 0` so it only checks once
per turn. Use `--json` (cannot be combined with a non-text `--format`) to
receive a raw page of events instead of a summary.

## watch

```text
cruxible watch [--on TYPE]... [--exec CMD] [--after CURSOR] [--cursor-file PATH]
               [--once] [--json] [--reconnect-delay SECONDS]
```

Watch starts at the current head and prints one line per event. Use `--json`
for JSON lines. Filter by `generation_accepted`, `proposal_submitted`,
`proposal_approved`, `proposal_rejected` (including withdrawals),
`proposal_activated`, `inbox_added`, or `next_changed`.

For example, `cruxible watch --on proposal_approved --once` waits for the next
approval. Use `--exec CMD` to run a local shell command for each match. It
receives event JSON on stdin and the variables `CRUXIBLE_EVENT_TYPE`,
`CRUXIBLE_EVENT_CURSOR`, `CRUXIBLE_EVENT_SEQ`, `CRUXIBLE_INSTANCE_ID`,
`CRUXIBLE_PROPOSAL_ID` and `CRUXIBLE_GENERATION_GIT_OID`. An unsuccessful
command logs its exit status and watching continues unless you used `--once`.

Watch reconnects with the last cursor. Use `--cursor-file` to resume across
runs or `--after` to override the saved cursor. Notifications are best effort.
If a cursor has expired or the daemon rebuilt the event log, watch warns and
resumes from the current head. Run `cruxible next` to refresh your view.

## console

```text
cruxible console [--port N] [--no-open] [--instance ID]
```

Opens the read-only console in your browser, served by this install: no Node,
no checkout, no settings file. It listens on `127.0.0.1` only, in the
foreground, until Ctrl-C. `--port` defaults to `0`, a free port; a port in use
is refused by name. `--instance` defaults to the instance the CLI context
names (`--instance-id`, `cruxible context use`). `--no-open` prints the link
without opening a browser.

It reads through the daemon the CLI context names (`--server-socket`,
`--server-url`, `CRUXIBLE_SERVER_SOCKET`, remembered context, else the default
socket), with the same credential the CLI would send (for a TCP daemon,
`CRUXIBLE_SERVER_BEARER_TOKEN`; a read-only one is enough). It does not start a
daemon: with none answering it says so and how to start one.

What it does and refuses:

- **Reads only.** It forwards the console's read routes (`head`, `orient`,
  `get`, `get-batch`, `query`, `next`, `since`, proposal review, inbox, run and
  Procedure readings, Runbook preview, `kits`, `providers`, `host`, `whoami`,
  `/version`) and refuses every other route with 403 before it reaches the
  daemon.
- **One browser per run.** The printed link carries a one-time token. Opening
  it stores a second session token in that browser's storage for this exact
  address (port included) and moves to a clean URL; the console sends it with
  every API call. No cookie is used: cookies reach every server on
  `127.0.0.1`, whatever its port. Other tabs of the same browser work; run the
  command again for another browser, and an old run's session stops working.
- **This machine only.** Requests must name `127.0.0.1:<port>` or
  `localhost:<port>` as their host and, when the browser says, come from that
  same origin. It sends no CORS headers. The daemon credential never reaches
  the page, and the browser's cookies never reach the daemon.

The built console ships inside release wheels: the release job builds the
cruxible-app commit `scripts/console_release.json` pins, refuses one whose
pin does not match this core, and refuses to publish a wheel that does not
carry it. An install without it (a source checkout) says so; build one into
the package with `python scripts/build_console.py --console PATH --commit
SHA`, or run the console's own dev server from a cruxible-app checkout.

## host and workspace

~~~text
cruxible host create [--instance-id ID] [--workspace DIR] [--replace]
  [--dry-run|--commit] [--at DIGEST] [--json]
cruxible host show INSTANCE_ID [--json]
cruxible workspace attach [--instance-id ID] [--replace] [--no-floor-delivery]
  [--dry-run|--commit] [--at DIGEST] [--json]
cruxible workspace detach [--instance-id ID] [--dry-run|--commit] [--at DIGEST] [--json]
~~~

`cruxible init` creates the host itself when no instance is selected, so a new
project is one bare `cruxible init`; `host create` stays for allocating a host
without becoming its owner. `host create` allocates an empty daemon-owned host
and remembers it. When the selected daemon
is reached through `--server-socket` or `CRUXIBLE_SERVER_SOCKET`, the command
also registers the selected Git worktree with the daemon. Every selected
workspace gets an atomic `.cruxible/coverage.json` v2 write containing exactly
one transport, the instance ID, and the fixed floor profile; bearer credentials
and secrets are never inputs to that writer. A differing config is refused
unless `--replace` is explicit. Because the binding may carry a local socket,
the writer adds `.cruxible/coverage.json` and the derived schema stub
`.cruxible/schema.py` to this repository's machine-local `.git/info/exclude`
rather than changing a shared ignore file.

Daemon floor delivery is on by default when a local workspace is registered.
`workspace attach` enables it unless `--no-floor-delivery` is supplied;
`floor delivery STATE` takes `on` or `off`: `off` opts out after
attachment, and `on` restores it.

A TCP client never sends its local path to the daemon. Implicit attachment from
inside a TCP worktree remains refused; explicit `--workspace DIR` instead writes
a client-local `server_url` binding without claiming daemon registration. Use a
local socket when the daemon must advertise ledger refs into that worktree.

With auth on, `host create` is authorized by the daemon's runtime bootstrap
secret, which is its unscoped operator credential. That authorization is
repeatable, exactly as it is for `server status`, `server restart` and
`server stop`: a daemon hosting several instances allocates each of them with
the same secret, and `credential claim-bootstrap` -- claimable once per host,
so each host claims its own first ADMIN credential with the same secret and no
restart -- does not revoke it. An instance-scoped credential cannot allocate a host on the
daemon that hosts it, and the refusal names the bootstrap secret as the
credential to present.

`host show` is a zero-authority inspection of workspace registration, exact
compiler coordinate/revision, and write compatibility; the CLI adds the selected
transport. The daemon-local managed root is visible only to an unscoped operator,
not an instance-scoped credential. `workspace attach` requires a Unix socket, so
the daemon can see the path it is asked to register. A host with no worktree
registers this one, whether or not Cruxible is already initialized under it: an
initialized host attaches in place (nothing is rebuilt) when the worktree is in
its ledger's Git object format and holds no part of its managed root, and it
advertises the accepted ref into the worktree at once. A host already
registered to this worktree just gets the client config. Either way
`.cruxible/coverage.json` is written only once the daemon holds the exact
current worktree. A host registered to a different worktree is a typed refusal
naming `workspace detach` as the repair, and no config is written. `host create
--workspace` and `init --workspace` take the same attach path.

`workspace detach` releases a host from the worktree it registers. The registry
holds one host per worktree, so moving a worktree to a second host needs the
first one released; nothing governed changes, the host keeps its ledger and
every read it has ever served, and it stops being the host of this directory.
It requires the same local socket for the same reason attaching does. The
instance's own ADMIN credential or the bootstrap secret may detach it. It refuses
while the host still registers projection blocks in that worktree, because
detaching under them leaves a page carrying markers no host owns: depublish
those blocks (`cruxible block depublish`) first.

## init

~~~text
cruxible init [--key-dir DIR]
  [--principal-id ID]
  [--reviewer-key-dir DIR]
  [--require-independent-approval]
  [--recovery-key-dir DIR]
  [--recovery-principal-id ID]
  [--profile local|cloud]
  [--workspace DIR] [--replace]
  [--object-format sha1|sha256]
  [--mirror-url URL] [--json]
~~~

With no instance selected, init first creates a host (as `host create` does),
selects it, and initializes it: a retry after a failure initializes that same
host. Makes you the owner under `--principal-id` (default: the configured
`CRUXIBLE_PRINCIPAL_ID` / global `--principal-id`, which must agree with the
flag, else your OS username lowercased; a username that is no principal ID is
refused with the `--principal-id` repair). `--key-dir` defaults to
`$XDG_CONFIG_HOME/cruxible/keys/INSTANCE/PRINCIPAL` (`~/.config` when unset): a
per-user path outside the workspace and the daemon state root. Every custody
directory (owner, reviewer and recovery, default or explicit, with symlinks
resolved and case ignored) is refused inside either before any host is
allocated or key generated; a refused default is reported after the new host
is selected, so the retry initializes that host. On a local socket the new host
is created attached to the worktree, so a worktree already attached to another
host refuses before any host exists. On an auth-off daemon the init request claims that
principal, so no bootstrap secret is needed. With auth on, no one bearer token
both allocates a host (the bootstrap secret) and initializes it (the host's
claimed admin credential), so init with a bearer token and no selected host
refuses before creating anything and names the three steps: `host create`
with the secret, `credential claim-bootstrap`, then `init` with the admin
token. Init of a selected host that init already ran for (its owner key is in
custody without a retry marker, or the daemon reports the host initialized) is
refused before anything is written, naming how the host was selected and the
repair: `context clear` to start a new project, or `context use --principal` to
act on that host. Init writes the owner's settings
file (`DIR/cruxible.env`) and remembers it in the CLI context, so later commands
act as the owner without sourcing anything (see [context](#context)). An init
whose caller is not one of the owner principals it names is refused with
`cruxible.identity.init_owner_mismatch`.

Generates a client-held ordinary key outside the workspace and bootstraps the
ledger with its public principal record. A missing `--key-dir` is created with
mode 0700; an existing one must already exclude group and other access.
`--require-independent-approval` makes one non-creator approval mandatory and
adds a second ordinary principal, `reviewer`, to give it; `--reviewer-key-dir`
alone adds the reviewer without the policy. The reviewer's key directory
defaults to `$XDG_CONFIG_HOME/cruxible/keys/INSTANCE/reviewer`, beside the
owner's, and passes the same custody checks. Init writes the reviewer's
settings (`cruxible.env`) beside its key and prints how to act as it:
`cruxible context use --principal reviewer`, or `CRUXIBLE_ENV_FILE=PATH` for
another process (`--json` adds `reviewer_principal_id`,
`reviewer_private_key_path` and `reviewer_settings_path`). An owner principal
ID `reviewer` is refused when init makes the reviewer. Local key directories provide attribution
and repository hygiene, not a security boundary. Organization review normally
rides branch protection/CODEOWNERS on the state repository. The optional
recovery key remains lifecycle-only.

All target, topology, principal, and custody-path checks run before key
generation. If the server response is lost after generation, each custody pair
has a transport- and instance-bound local retry marker; the exact retry adopts
that pair and clears the marker after success. This is not general key import:
existing keys without the matching marker are refused. Re-seed with fresh
owner, reviewer, and recovery custody by default.

Successful initialization remembers the initialized instance and atomically
writes the selected workspace config before rendering either JSON or human
output. For a daemon-registered local worktree, the advisory `cruxible-ledger` remote
fetches accepted state as `cruxible-ledger/accepted` and open proposals as
`cruxible-ledger/proposals/<proposal-digest>`. These are remote-tracking refs only:
compare them, never check them out or merge them to admit governed state.

Explicit `--workspace DIR` over TCP writes only the client-local URL binding.
An instance initialized without daemon registration can register a worktree
later: `cruxible workspace attach` over the local socket attaches an initialized
host in place. It attaches an uninitialized host too: the registration, the
workspace config and the `--no-floor-delivery` choice all land, only the world
stub waits, and the command ends `Host INSTANCE_ID is not initialized yet;
next: cruxible init`. `init` in that folder then writes the stub, so the order `host create`,
`workspace attach`, `init` works.

The ledger's Git object format follows `--object-format`: with no flag it
inherits an attached workspace's format, and with no workspace it is `sha1`.
SHA-1 is the default because common Git viewers do not recognize a SHA-256
repository, and a ledger nobody can open is not evidence anyone can read. An
explicit `--object-format` that contradicts
the attached workspace refuses with the typed
`cruxible.init.object_format_conflict` before any state is written; instances
already initialized keep their pinned format forever. The
equivalent request field is `git_object_format` on the HTTP init body.

`--mirror-url` binds the ledger mirror during bootstrap, before subsequent
proposals. An instance can publish nowhere initially; `cruxible ledger set-mirror`
adds a destination later. See [ledger](#ledger) for URL syntax.

Initialization creates governed state only, and needs no provider checkout or
executable environment. A new instance starts with file reading built in: the
`cruxible-builtin` Provider, which serves `workspace.file` and `workspace.files`
and carries its own Contracts, is part of the first generation, so a Procedure
can read a workspace file with no install. No provider package may serve a
`workspace.` capability. Install other provider packages with
`cruxible provider install`; a package carries the shapes its operations use,
so it installs with no kit present.

## capture

```bash
cruxible capture read CAPTURE_DIGEST [--max-bytes BYTES]
cruxible capture erase CAPTURE --because TEXT [--dry-run|--commit] [--at DIGEST] [--json]
```

Verify a retained Capture and return its evidence metadata and bounded material as JSON.
CAPTURE_DIGEST is the full digest, the `CAP-<12 hex>` handle `get --detail
evidence` and Capture cards print, or a `sha256:` prefix of 12+ hex; a handle
or prefix must name one Capture, resolved exactly as the write verbs resolve
`--capture`: one accepted Claims cite, or one the instance holds that verifies
(`cruxible.capture.ref_ambiguous` lists the candidates,
`cruxible.capture.not_found` points at `orient --section captures`, and
`cruxible.capture.ref_scan_exhausted` asks for a longer handle when more share
the prefix than one bounded lookup examines).
Uses body-read permission and never refetches the external source. There is no
text form yet: the retained bytes are base64 in `material.body_access.body_base64`
(`cruxible capture read CAP-… | jq -r .material.body_access.body_base64 | base64 -d`
prints them; see [Reading a Capture's bytes](evidence-and-admission.md#reading-a-captures-bytes)).
The SDK equivalent is `cx.capture(digest)`, whose `.text` property (`.decode(...)`)
and `.json()` decode the bytes; its `.ref` can be passed to Claim authoring as `supported_by`.

`capture erase` destroys one Capture's retained body: its CAS commitment and
CAS source, the bytes replay reads. The envelope, its digest, its contract, the
landing records and an erasure record (who, when, the `--because` text) stay.
Only a Capture whose CaptureContract declares `erasure: authorized_by_rule`
(with the `playbill.capture-erasure-authority-v1` erasure-rule pin) can be
erased; anything else refuses `cruxible.capture.erasure_prohibited`, as do bytes
held in the ledger (`erasure_ledger_material`), a Capture with no retained body
(`erasure_nothing_retained`) and a body that is also a citing Claim's exact
content (`erasure_body_in_accepted_state`). It needs `graph_write`. It cannot be
undone, so it previews first: the preview lists the live Claims citing the
Capture and those it would leave with no retained evidence, and answers a state
digest; `--commit --at DIGEST` erases exactly what was previewed. Erasing
bytes that are present again (observed anew, or an interrupted erase) appends
another record. Afterwards `get --detail evidence` shows the Capture as erased,
`capture read` answers `body_erased` with the record, verdicts read the
evidence as no longer present (a field that requires current evidence reads the
Claim `stale (evidence erased)`, read status `ineligible`), and `next` lists a
Claim left with no retained evidence as `claim_evidence_erased`. A Claim citing
the erased Capture keeps its history and accepted judgments and can still be
revised or retired: it verifies on the Capture's envelope and the erasure
record. A new citation of the erased Capture refuses
`cruxible.claim.capture_unverified`; `rebind --capture` (or `rebind
--from-capture CAP --capture NEW` for every citing Claim) moves Claims onto a
fresh Capture under the same contract. A body missing with no erasure record is
a defect, not an erasure. The SDK equivalent is `cx.erase_capture(digest,
because=...)`; MCP is `cruxible_capture_erase`.

## body

~~~text
cruxible body store PATH|- [--json]
~~~

Stores exact bytes in inert CAS and prints their digest. Use it for Document
bytes that are not a catalogued workspace file (`document propose` then names
the digest) and for staging provider files; a catalogued file goes through
`files propose`.

## instance

~~~text
cruxible instance decommission --reason TEXT [--dry-run|--commit] [--at OID] [--json]
cruxible instance rebuild-next [--json]
~~~

Decommissioning is the terminal lifecycle state of one governed instance. It
stamps the reason, instant, and actor on the instance descriptor, so a daemon
restart replays the same state. Every further governed write refuses with the
typed `cruxible.instance.decommissioned` error naming the reason and the repair;
reads keep serving at the accepted coordinate, `next` reports the terminal state,
and `cruxible orient` marks the instance decommissioned.

Nothing is deleted. Every accepted generation, receipt, and body stays exactly
where it is, and archiving or erasing the directory afterwards is the operator's
own step — no verb performs it, and the state cannot be reversed. So the command
previews first and changes nothing; the confirmation is that preview's
coordinate: `--commit --at OID` (see [Previews](#previews)).

`instance rebuild-next` drops the `next` worker's facts and Claim rows and
derives them again from nothing, as on a first start, and clears the worker's
error. It is the repair a stalled `next` consumer names when the worker cannot
follow its logs forward. It changes no accepted state and no evidence, needs
`ADMIN`, and reports the coordinate, derivation format and how many Claims, row
keys and rows it rebuilt; `next` folds every Claim until it finishes.

## ledger

~~~text
cruxible ledger set-mirror URL [--dry-run|--commit] [--at OID]
cruxible ledger set-mirror --clear [--dry-run|--commit] [--at OID] [--json]
cruxible ledger publish [--timeout 0..60] [--dry-run|--commit] [--at OID] [--json]
~~~

The ledger is Git, so review is Git — but only for a reviewer who can reach the
ledger, and the daemon's copy is a bare repository under the instance root that
nobody else can open. A mirror is how the review flow leaves the host. Bind one
and the daemon schedules background publication after proposal submission,
approval, activation and withdrawal. Local writes return after durable local
completion; the publisher combines pending work into exact ref snapshots.

What travels: `refs/heads/main`, whichever of `refs/notes/cruxible-gen`,
`refs/notes/cruxible-eval` and `refs/notes/cruxible-approval` exist, one branch
per OPEN proposal under `refs/heads/proposals/`, and `refs/settled/archive` once
there is retained closed work. Activated, withdrawn and stale review branches
are removed; their commits and refused admission commits stay reachable through
that single archive ref. Historical review and readmission keep the
candidate bytes after Git collection. Old `refs/settled/<digest>` links no longer
resolve; retained commits can be opened by their exact OID. To retain this history
in a reviewer clone, fetch the custom archive ref explicitly:

~~~bash
git fetch origin refs/settled/archive:refs/settled/archive
~~~

Local legacy archive refs are folded into the single ref before deletion.
An old mirror or saved mirror state with per-proposal archive refs is refused.
Bind a freshly created mirror at a new URL to start a clean publication snapshot;
Cruxible does not migrate remote state.
The archive has fixed-size publication metadata, while its retained objects and
ancestry grow with history. It is retention metadata, not accepted-state authority.

**The mirror branch is named by the PROPOSAL DIGEST, not by actor and name.**
Two ref namespaces exist and they are keyed differently on purpose. The
daemon's own transport ref is `refs/proposals/<actor>/<name>` — an actor writes
to a ref they own, and each evaluated snapshot is parented on its accepted base. The branch a
reviewer sees, locally as `cruxible-ledger/proposals/<proposal-digest>` and on the
mirror as `refs/heads/proposals/<proposal-digest>`, is the projection of ONE
evaluated candidate, which is what a digest names and what a name does not: the
same `<actor>/<name>` ref carries a different candidate after every
resubmission. So `git diff cruxible-ledger/accepted...cruxible-ledger/proposals/<proposal-id>`
takes the whole digest that `proposal list --full-ids` and `proposal review
--full-ids` print.

The publisher captures exact object IDs and pushes them atomically. `main`
always fast-forwards. Updates and deletions of known review refs use explicit
expected-old-ID leases; unexpected remote changes report divergence. A stale
push cannot update notes while its main update is rejected. Remote hosts must
support atomic Git pushes. Snapshots exceeding the current 64 KiB argument
budget report a publication failure rather than splitting the atomic update.

A push that fails never refuses the write that preceded it. The ledger on disk
is the record and the remote is a copy, so a network that is down, a credential
that expired or a remote that was deleted puts the `ledger_mirror` facet of
`cruxible next`'s status at `behind`, carrying the URL and Git's own reason.

Remote discovery and push each have a 30-second deadline; one attempt may
therefore take up to roughly 60 seconds. These commands run in a background
worker. Failed attempts retry at most three times for a request; newer work,
explicit publication or reopening can start another attempt. Reopening repairs
missed scheduling from durable ledger and evidence records.

Use `ledger publish` before relying on a remote review view. It requests
publication and waits at most `--timeout` seconds (default 60); zero only queues
work. The JSON receipt includes `wait_sequence`, `published_sequence`, and the
exact `published_refs` acknowledged by the remote. The barrier succeeded when
`wait_sequence` is non-null and `published_sequence >= wait_sequence`. Newer work
may still be `pending` or `publishing`. Failure is `behind`, and the command
then exits 1 (with or without `--json`), so `ledger publish && ...` stops on a
stale mirror; Git's multi-line reason prints under `Detail:`, one indented line
at a time. A timeout returns the actual pending/publishing status and exits 0,
as do a preview and `--timeout 0`. A destination change interrupts the old wait.
A success acknowledges that snapshot at that time, not permanent remote durability.
Missing local status is rebuilt; it is not ledger authority.

Use a credential-free HTTPS or SSH URL, including `user@host:path` for SSH.
The daemon refuses plaintext HTTP and disables redirects and Git hooks.
For authenticated HTTPS publication, set both `CRUXIBLE_MIRROR_TOKEN` and
`CRUXIBLE_MIRROR_TOKEN_URL` in the daemon environment. The latter must match
the complete HTTPS repository URL exactly, including the port and path. Git
receives an origin-scoped header only for that URL. SSH uses the daemon's
own identity.

For local development only, set `CRUXIBLE_LOCAL_MIRROR_ROOT` to an absolute
directory containing trusted bare repositories. Absolute paths and plain
`file:///` URLs must resolve inside that directory and outside daemon state.
Removing the setting disables local publication. You can still clear an old
binding with `ledger set-mirror --clear`.

Create the remote in the ledger's own object format — `git init --bare
--object-format=sha1` or `sha256`, matching `cruxible init --object-format` —
because Git refuses a push between repositories with different hash algorithms.

`set-mirror` publishes immediately, so a wrong credential or an unreachable host
is reported at once rather than at the next governed write. It stays bound
either way: a remote that is temporarily unreachable is not a wrong remote.
`cruxible orient` prints the URL a reviewer clones (`mirror_url` in
`--json`), and `cruxible next` reports the mirror's health with its repair.
`set-mirror --clear` unbinds the mirror: nothing more is published, and what
was already sent stays on the remote. It commits by default; `--dry-run`
previews it. The equivalent surfaces are `POST /{instance}/ledger/mirror`,
`POST /{instance}/ledger/mirror/clear` and the `mirror_url` field on the init
body.

## provider

~~~text
cruxible provider list [--json]
cruxible provider move NAME --to newest|BUILD [--only NAME]...
  [--dry-run|--commit] [--at OID] [--json]
cruxible provider retire NAME/BUILD [--dry-run|--commit] [--at OID] [--json]
cruxible provider install NAME[==VERSION] | WHEEL [--lock FILE]
  [--dependency WHEEL]... [--extra NAME]... [--control-domain NAME] [--reverify]
  [--move [--only NAME]...] [--dry-run|--commit] [--at OID] [--json]
cruxible provider publish FILE [--name NAME] [--version VERSION]
  [--move [--only NAME]...] [--control-domain NAME] [--runtime-wheel WHEEL]
  [--dependency WHEEL]... [--build-dependency WHEEL]... [--wheelhouse DIR] [--declares FILE] [--offline]
  [--dry-run|--commit] [--at OID] [--json]
~~~

`provider list` names every live Provider build installed here (the built-in
`cruxible-builtin` included) with its package, version and operations
(`get Provider:NAME` shows what each serves), then the packages a configured
provider repository offers.

Installation requires **ADMIN**. A package name resolves through the daemon's
configured repository when it has one. Otherwise it installs from the provider
index: the newest final release, or exactly `==VERSION`. The first configured
index that lists the package is the only one consulted, the wheel must match the
hash the index publishes, and the environment is materialized from the lock the
wheel embeds. With no `provider_index_urls` configured, the index is PyPI
(`https://pypi.org/simple/`, files from `https://files.pythonhosted.org/`). A
local wheel requires `--lock`; `--dependency` supplies local or offline locked
dependency wheels, and the registry dependencies the lock pins resolve by hash
from the configured indexes, or from PyPI when none is configured. Local paths
are read by the client and transferred through CAS, so this also works against
a remote daemon.

The shared installer prepares an exact Python environment, verifies it once,
and proposes the package's Provider build through ordinary acceptance. A
package speaks provider runtime protocol 2.0: its `registration.json` (schema
3) declares typed operations, each with its `description`, its `source`
(`path`, optional `repository` and `revision`), the capability names it
`serves` (at most 16, no versions), its own request and result Contracts
(`name@N`), its effect, `may_truncate` when it may return a truncated listing,
the refusals it may return (each with a detail Contract) and the manifest
entrypoint that serves it; one entrypoint may serve several operations. Its
`declares` block carries a copy of every Contract and CaptureKind those
operations reach, with `built_against` recording which capability and kind
versions the copies came from. The copies are never installed as instance
definitions, so a package installs with no kit present. The install refuses
an operation that serves a `workspace.` capability
(`cruxible.provider.capability_reserved`: core serves those), a result
Contract that is itself a Capture rather than naming it as a field
(`cruxible.provider.result_is_capture`), a reference that does not resolve
inside `declares`, a copy the operations do not reach, an operation declaring a
refusal code the provider runtime reserves, and any registration not in schema
3. Fit to a Procedure slot is not checked at install: it is checked when a
Line binds the slot. Cruxible classifies no input: an occurrence admits every
input that passes its operation's request Contract, and what a provider cannot
serve, it refuses itself under a code its operation declares.
The registration lands at once when the approval policy requires no approval;
otherwise it stops at proposed (`awaiting_approval`) for the ordinary review and
activation. It returns `ready`, `awaiting_approval`, or `blocked` (a landed
registration whose runtime requirements are missing is `blocked`, with
per-operation missing requirements), and `would_install` for `--dry-run`, which
a local wheel refuses. `--control-domain` names the control
domain the Provider definition records (default `operator`); `--at OID` commits
only if accepted state is still the coordinate a preview answered at.
Installation requires the current compiler; an instance on an older one runs
`cruxible compiler upgrade` first. Installing grants nothing: credentials,
grants, and invocation remain separate.

`--move` also moves every live Line bound to another build of the provider onto
the installed build (`--only Line:NAME` narrows them), in the same proposal as
the registration: exactly what `provider move NAME --to BUILD` would write once
the build landed, judged as one change. A carried observation-only settle grant
keeps settle (and its Line's enablement) under the same conditions as `provider
move`; any other carried grant demotes in that proposal and says why. The
result lists each Line moved, the automation carried and what stopped; a move
that cannot be made is `blocked` with nothing proposed. With no Line on another
build, `--move` installs plainly. The installation itself does not depend on
`--move`: the same package keeps its prepared installation either way.

`provider publish FILE` builds a provider from one Python file whose operations
are `@derive` functions (`cruxible-provider-runtime` 0.6.0 and later) and
installs it as `provider install WHEEL --lock` would. The client runs `python -m
cruxible_provider_runtime.single_file` in the interpreter
`CRUXIBLE_PROVIDER_RUNTIME_PYTHON` names, else from `--runtime-wheel`, else in
its own interpreter when its runtime has the packager, else through `uv run`
with the published runtime. The Contracts and CaptureKinds the operations
reach are read from this instance (one `get` per shape, following each
Contract's pins and each CaptureKind's record-set rows); `--declares` supplies
shapes the instance does not hold and wins over the instance's copy. The file
becomes `<module>/__init__.py` of a one-module project (the module is FILE's
stem; the distribution and provider name default to the stem's canonical form,
`stock_signals.py` -> `stock-signals`), which is locked with `uv lock` and
built with `uv build --wheel` under a pinned build backend, so one file and
pool give one wheel and one build. Without `--version` the version is
`0.0.0.devN`, `N` taken from the digest of the file, its names and its shape
pool. `--runtime-wheel` locks against that runtime wheel and transfers it;
`--dependency` wheels are lock sources (`--find-links`) and are transferred;
`--wheelhouse DIR` locks, builds, and installs offline using the wheels in DIR (flat or provisioned in `runtime/`, `deps/`, and `build/`). Supply one target-compatible wheel per distribution in each scope. A separate `build/` can pin a different backend dependency version. `--offline` locks and builds from the uv cache and those wheels. A file the
packager refuses (it fails to import, a `@derive` is invalid, or it defines no
operation) is reported as that typed error before anything reaches the daemon.

For declarative pipelines, author `Pipeline(...)` with explicit `output=Emit(...)` or
`outputs={...}` and stage the Procedure, reducer code, Line, and Mandate atomically with
`cruxible pipeline stage TARGET` or `tx.stage(pipe, ...)` instead of `provider publish`.
Renew a demoted Mandate with `tx.renew_mandate(name, grants="settle", expires="P30D")`
under the instance approval policy.

Retries reuse the prepared installation and an open registration proposal.
Package updates create a new environment and preserve earlier deployments.
Runs reuse the retained verification record without hashing the environment.
Treat installed environments as immutable; `--reverify` detects manual changes
and refuses drift instead of silently resealing or repairing it.

Installing is an operator job, so the SDK has no install method; the transport
`client.install_provider` takes a typed request. MCP: `cruxible_provider_list` and
`cruxible_provider_install`. HTTP: `GET /{instance}/providers`
and `POST /{instance}/providers/install`.

## kit

~~~text
cruxible kit build --id ID --version X.Y.Z --owns PREFIX. [--owns PREFIX.]...
  --out KIT_DIR [--provider PACKAGE_DIR]... [--default-provider PACKAGE_DIR]...
  [--automation-template FILE] [--file PATH]... [--recipes FILE] [--scripts FILE]
  [--json]
cruxible kit add KIT [--source TEXT] [--keep IDENTITY]... [--keep-local-edits]
  [--keep-build Line:NAME]...
  [--retire-dependents IDENTITY]... [--allow-downgrade] [--detail]
  [--dry-run|--commit] [--at OID] [--json]
cruxible kit pull REFERENCE --out DIR [--layout] [--json]
cruxible kit status [--offline] [--json]
cruxible kit remove ID [--detail] [--dry-run|--commit] [--at OID] [--json]
cruxible kit adopt KIT[:RECIPE] [--list] [--param NAME=VALUE]... [--dry-run|--render]
  [--yes] [--no-accept] [--from KIT] [--json]
cruxible kit run KIT[:SCRIPT] [--list] [--from KIT] [--json] [-- ARGS...]
~~~

`adopt` renders one of an installed kit's recipes (`KIT` alone names its
`default` recipe) with the `--param` values and submits it through the ordinary
`write` surface, under your approval policy; `--dry-run` previews, `--render`
prints the change set, `--list` names each recipe's parameters; the preview
names the target, each Mandate's scope and expiry, each Line's providers and
network origins, and its `--yes` rerun line keeps the selectors you gave. `run`
runs one of its scripts with this CLI's interpreter and connection, client-side,
on a private verified snapshot of the kit files. A script's `mode: read_only` is
the publisher's declaration, not a sandbox: it runs as a local Python process
with your CLI session and environment, and the daemon governs any proposal it
submits. Both first look up the kit's receipt, check that the client's cached
copy (`<state-root>/kit-files/`, written by `kit add --commit` and `kit pull`;
`CRUXIBLE_KIT_CACHE_DIR` overrides) is the installed release (its content digest
and the receipt's bundle digest), and verify every file against the manifest's
sha256; a missing copy is fetched from the recorded source or `--from`, and
`--from` or `kit pull` replaces a damaged one. Refusals: `cruxible.kit.not_installed`, `cruxible.kit.cache_invalid`,
`cruxible.kit.entry_unknown`, `cruxible.kit.recipe_param_invalid`,
`cruxible.kit.recipe_invalid`.

`KIT` is a kit directory, an OCI image layout directory, or a registry
reference. A short name resolves under `ghcr.io/cruxible-ai/kits`: a bare name
without a tag (`security`, or `ghcr.io/acme/kits/foo`) resolves to the highest
published `MAJOR.MINOR.PATCH` release tag and pins its manifest digest, while an
explicit tag (`security:1.5.0`) or digest (`localhost:5000/kits/foo@sha256:...`)
pulls that exact release.

Distributed, a kit is an OCI artifact (`application/vnd.cruxible.kit.v1`): the
manifest is its config blob and the artifacts (with any bundled provider files
under `providers/`) are one deterministic, uncompressed tar layer, so rebuilding a
release gives the same manifest digest.
There is no `kit push`: official kits are published by Cruxible's release
tooling, which never moves an existing version tag to different content.
`pull` fetches and verifies a kit into a kit directory (or, with `--layout`, an OCI image
layout for offline transfer) without installing it. Its `REFERENCE` takes the
same forms as `KIT`: from a kit directory or layout it writes the same files a
pull of that release from a registry writes. Every blob is checked
against its digest, a digest reference must match the manifest pulled, and blobs
are cached by digest under `CRUXIBLE_ARTIFACT_CACHE` (default
`~/.cache/cruxible/artifacts`) and re-hashed on every use; responses are bounded
while they stream, and layers admit only plain regular files. Registry
credentials come from `CRUXIBLE_REGISTRY_USERNAME` and
`CRUXIBLE_REGISTRY_PASSWORD`, apply only to the host named in
`CRUXIBLE_REGISTRY` (for example `ghcr.io`), and are sent only to a token realm on
that host. Every other registry is contacted anonymously, a registry token is
never sent to another origin (such as an upload location), and nothing is sent
over a downgraded scheme. The client does all fetching: the daemon receives only the verified
bundle. The receipt records where it came from: a registry reference pinned to
its manifest digest, a layout with its digest, or a directory's name (`--source`
records another origin, such as the registry reference a directory was pulled
from, so `kit status` can check it for updates).

A kit is one release of definitions: ClaimTypes, SubjectKinds,
CaptureContracts, Contracts, capabilities, QueryDefinitions, Procedures and
Documents, plus the provider packages its Procedures run on. It never carries
authority (governance, principals, mandates), local binding (Provider
artifacts, Lines) or state (Subjects, Claims). A kit directory holds
`cruxible-kit.json`, the artifact bytes under `artifacts/` and the bundled
provider files under `providers/`. A Procedure moves its pins through its
graph (its definition digest is recomputed).

Required kits. A kit's manifest may list `requires: [{kit_id, min_version}]`.
`build` leaves out pins and required external `SubjectKind` references to any
installed kit's definitions and records that kit's version. For a required union
of external kinds, `build` lists each kit supplying a live alternative once.
All listed kits must be installed at their minimum versions or later, even
though one live alternative satisfies the union. Unions naming a kind in the
kit being built, optional Contract `subject<...>` fields and unowned kinds stay
optional. `add` refuses `cruxible.kit.requires_missing` below `min_version` and
`cruxible.kit.requires_unresolved` when a left-out pin or required `SubjectKind`
is absent (or `--retire-dependents` would break a dependent kit); upgrades keep
dropped `SubjectKind`s and key ClaimTypes live while dependents need them.
`remove` refuses `cruxible.kit.remove_required` (and blocks local dependents).
`status` and the `add` preview print each requirement and whether it is met
(`requires base >= 1.0.0: met (installed 1.0.0)`, or `not met (not
installed)`). `base`, the kit Cruxible bundles, resolves to the bundled
directory before any registry: `kit add base` installs or upgrades it offline.
`kit remove base` refuses `cruxible.kit.base_required`: the base kit holds the
capabilities and Contracts that workspace reads and web fetches name, and a
definition it retired could not be added back. The repair is to leave it
installed and retire any one of its definitions you stop using in an authored
change. The check asks whether the kit holds a definition exactly as the
bundled base kit ships it, so it holds across an update from another source;
a kit merely named `base` with its own definitions is removed as usual.

Provider packages. A kit ships the provider its own Procedures run on (for
example a domain parser) as the package's built wheel, the uv lock it was built
with, and the wheel of each dependency that lock names by path; registry
dependencies are
never bundled and resolve by name, pinned by the lock's hashes, from the daemon's
provider index (PyPI unless the operator configured `provider_index_urls`). The
kit never carries source. `--provider PACKAGE_DIR` (repeatable) names a package
directory in the kit's source tree: its `pyproject.toml`, its `uv.lock`, and in
`dist/` its built wheel plus the dependency wheels (`uv build --wheel --out-dir
dist` for each). The CLI stages the files through the body store and the
manifest records each package (provider id, package, version, operations)
with the sha256 of every file. `build` refuses `cruxible.kit.provider_not_bundled`
when a carried Procedure pins a Provider the kit does not bundle, and
`cruxible.kit.provider_build_differs` when the bundled wheel, lock or path
dependency wheels are not the build this instance installed (the dependency
closure is compared through the materialization digest, resolved for this host
from the bundled files). Cruxible's built-in provider, `cruxible-builtin`, is never
bundled or carried: a kit pins it as it is, and `add` requires this instance
to hold the same one.

Default providers. A kit whose Procedures have a slot for a general-purpose
capability (such as `web.fetch`) can name a default implementation instead of
bundling one:
`--default-provider PACKAGE_DIR` (repeatable) names a published package laid out
as for `--provider`, with the published wheel in `dist/`. The manifest records
the package, its exact version, the wheel and lock digests (`delivery: index`)
and carries none of its files; the lock given must be the one the wheel embeds
(`cruxible.kit.provider_lock_not_embedded` otherwise), because `add` installs the
default by name and version from the daemon's provider index (PyPI unless the
operator configured `provider_index_urls`), where its path dependencies come from
the same index; `kit build` therefore never needs the wheels of the default's path
dependencies in its `dist/`. A daemon with `provider_repository` configured
installs a package by name from that checkout only, so it refuses the default's
exact-version install: install the repository's build with `provider install`
first (the default is then `satisfied`), or add the kit on a daemon without one.
The `add` preview says which: an index default it would install reads `would
install (by name from the provider index at exactly VERSION ...)`. `add` skips the install (`satisfied`) when no Procedure the kit
carries pins the default and, for every slot the kit's Procedures declare,
some other live operation serves its capability and fits; those slots then
bind to it. Otherwise it installs the default pinned to the recorded
wheel and lock: the index's listing must name the recorded wheel hash before the
wheel is fetched, and the lock it embeds must match before any dependency is
fetched or any environment prepared, so another build at the same name and
version is refused (`cruxible.provider.index_build_differs`) with nothing
prepared, registered or proposed.

Authoring a kit that ships its provider:

1. Write the provider package in the kit's source tree (start from the provider
   template), `uv lock` it, and build its wheel and the wheel of each dependency
   its lock names by path into its `dist/`.
2. Install that wheel on the authoring instance (`cruxible provider install
   dist/WHEEL --lock uv.lock --dependency dist/RUNTIME_WHEEL`) and author the
   kit's Procedures against it: each slot names a capability its operations
   serve.
3. `cruxible kit build --id ID --version X.Y.Z --owns PREFIX. --provider
   PACKAGE_DIR --out KIT_DIR`.
4. Change the wheel only with a new package version: consumers holding another
   build of a bundled provider refuse the kit until it is replaced.

A release is self-contained. `build` exports every live definition whose
identity starts with an `--owns` prefix, plus every definition those pin, as
snapshots with no predecessor that pin only the release's own digests; a pin into
anything a kit cannot carry refuses the build (a Provider pin stays as built and
names a bundled package). The release content digest
therefore names the same definitions wherever the kit is installed, and any
release can be installed on its own. The manifest records where it was built
(the building instance, its accepted coordinate and the building principal),
shown by the install preview and `kit status`: claimed, not proven, and not part
of the release identity.

`add` diffs the release against this instance and always proposes that diff as
one change set: a missing definition is added as released, a changed one is
replaced by a successor naming this instance's current digest, and pins are
remapped to the digests this instance actually holds. A definition this instance
holds differently takes the release's version as a successor of its own, and the
preview says what that does here: `overwrites your edit` (edited since install,
compared by content, so a reverted edit is no edit, and a pin that only
followed a kit definition's own succession is no edit either), `re-adds a retired
definition`, `takes over a definition you defined outside the kit`, or `replaces a
definition the kit depends on`. `--keep IDENTITY` (such as
`ClaimType:acme.account.seats`, repeatable) and `--keep-local-edits` keep this
instance's version instead (the preview reads `keep: X (keeps your edit)`, and
`kit status` lists `kept: X (your edit)`); the receipt records each kept divergence, so a later
release that leaves that definition as it was does not ask again. Every live
artifact pinning a replaced definition takes one successor in the same change set,
carried to the kit's final definitions (a Procedure moves its pins through its
graph); the preview
counts each definition's dependents rather than listing them.

A definition the kit installed that the release dropped retires when nothing
live depends on it. Dependents include the live ClaimTypes whose evidence rules
admit captures under a dropped CaptureContract (by identity or exact digest),
though no pin names it. One with live dependents is kept until a decision names it:
`--keep IDENTITY` keeps it live, `--retire-dependents IDENTITY` retires it and its
dependents. A kept definition stays the kit's even when a later release narrows
its prefixes. Changing a definition another installed kit owns or holds, or
owning a prefix that overlaps another kit's or takes in a definition it holds,
blocks the change. `add` refuses a release older than
the installed one unless `--allow-downgrade`, and the preview names the transition
(install, upgrade, downgrade, reinstall).

The answer lists the paths a change touches and counts the ones it leaves as
they are (`unchanged: N`, the `unchanged` field in `--json` and MCP);
`--detail` (MCP `detail: true`) lists every path.

`add` and `remove` land at once when the instance's approval policy requires no
approval and the request's tier may activate (`graph_write`), like value
writes; otherwise they stop at proposed for the ordinary `cruxible proposal
approve`, which activates them. Below `graph_write` (a capped MCP server, say)
the result's detail says `Not activated: ... Next: someone who can runs
cruxible proposal activate ID`. A kit proposal waiting for an independent
approver goes stale when other writes land first, and it is not rebased: run
the same `kit add` (or `kit remove`) again for a fresh proposal at the head,
then have it approved. The refusal an approval or readmit of the stale one
gets names that command as its repair. `add`
records a `kit_receipt` Document, `documents/kit-<id>.json`, with each path's
release digest, installed digest and content digest, and the bundled packages.

A kit that bundles provider packages proposes them together with its
definitions, as one change. A commit stages each file in the daemon's body
store (the CLI and MCP adapters do it; a preview stages and installs nothing
and reports `would install`), then prepares each package not yet installed,
which needs the install permission (`ADMIN`); preparing registers and proposes
nothing. It then submits ONE proposal holding every missing provider build,
the kit's definitions (checked against those builds), the Lines moved to the
kit's builds and the kit receipt: one review lists every provider's operations
and reach beside the definitions, and one approval lands them all in one
generation, at once when the approval policy requires none. A provider that
cannot be prepared refuses the add before anything is proposed. A resume left
by an earlier version's two-step add (`awaiting_providers`) still completes:
`kit status` lists each recorded resume (`waiting`, `proposed` with its
proposal, or `blocked` with why), a blocked one is also a `kit_resume_blocked`
row in `next`, and a later commit `kit add` of the same kit replaces the
record. A commit first reads the staged files
(metadata only), refuses `cruxible.kit.provider_manifest_mismatch` unless they
reproduce the manifest, and refuses what the current state already decides
(ownership overlap, a definition another installed kit owns or holds, a pinned
built-in held differently, a disallowed downgrade, a missing required kit)
before installing anything; after installing it refuses
`cruxible.kit.provider_not_installed` unless every bundled Provider is live. A
package already installed from the same wheel, lock and dependency closure is
unchanged (a preview, which has no files, compares wheel and lock). Provider installs add builds at `providers/NAME/BUILD.json`, with exact identities
`Provider:NAME/BUILD`. A build key covers its provider name, normalized distribution,
version, wheel hash and lock hash or image digest; it excludes host materialization.
Pins remain exact. Bare names in new authoring resolve to the live build registered
most recently, even for a downgrade; an explicit build name chooses that build.
Signing-key and Capture-declaration successors preserve a build's original
registration order, including legacy single-path builds.
Existing single-path Providers remain readable without a rewrite, and
`cruxible-builtin` keeps its single path.

`kit add` installs the release's builds and moves every live Line bound to another
build of those provider names (over the kit's Procedures and your own) to the exact
shipped build in the definitions change set. Its preview lists every re-pin, every carried disabled Line, and every
Mandate losing settle. Procedure-definition successors carry these too. Triggers
stay unchanged. `next` names each disabled upgrade with `line enable` as its repair;
settle requires an explicit same-name Mandate re-grant through normal authoring and
approval. Subject-creating workflows keep their namespace and report the need for
explicit propose namespace authoring. Retirement still stops dependent automation.
Pass `--keep-build Line:NAME` (repeatable) to keep a Line's current builds.
Other Lines stay as they are. Old builds remain installed; kit add neither
reports nor retires them.

`provider move NAME --to newest|BUILD` previews by default and moves Lines
and their dependents as one governed change. Both `--only NAME` and `--only Line:NAME` select an individual Line for move, install, or publish.
Its preview names re-pins, disabled Line carries, propose-only Mandates and retirements; `--commit --at OID` submits it,
and like `kit add` it activates only when the request's tier may (`graph_write`).
It requires **GOVERNED_WRITE**. `provider retire NAME/BUILD` requires **ADMIN**,
previews by default, refuses while live definitions pin it, and keeps its runtime
environment. Retired builds are hidden from new authoring. No command here collects
old environments.

`status` lists installed kits, each with the content digest `kit add` pins
(`base 1.0.0 content sha256:...; up to date`), the kit paths edited locally,
the divergences kept on purpose, where each release was built, and each
provider package with its delivery and install state here (`installed`, `differs` with the installed
version, `satisfied` for a default another live Provider stands in for, or
`missing`). For a kit installed from a registry
the client lists the repository's tags (MAJOR.MINOR.PATCH, short timeout) and
shows the latest available version; an installed version equal to the
available one but with other content reads `differs from the available
VERSION, content sha256:...`, not `up to date`. `--offline` skips the check,
and a kit from a directory or layout shows its local source. A kit add stopped
at its proposal (the base kit add of `init --require-independent-approval`,
or a resumed add) is listed with its state and proposal, and while that
proposal is open, `next: cruxible proposal approve ID --signer-id
'<SIGNER_ID>'`; `No kits installed.` prints only when there is neither. Installing an update stays explicit:
`kit add REFERENCE` (highest published release) or `kit add REFERENCE:VERSION`. `remove` retires what a kit owns (never what it only
carries, and never a bundled provider, which stays installed). It keeps the
kit's Contracts, capabilities, Documents and the endpoint ClaimTypes of its pair
kinds, with the reason on each `keep` plan line. A path edited
since install blocks it, and so does any live Claim or definition that still
depends on what it would retire (`Refused: cruxible.change_set.incomplete_closure`):
the refusal counts the dependents by kind, names a few, and gives the repair
(retire the automation you authored over the kit, retire the Claims Subject by
Subject with `cruxible retire KIND/ID --with-claims`, or keep the kit); there is
no option that retires Claims, and the removal never retires automation you
authored over the kit (Lines, Mandates, Triggers, Runbooks): it stays yours. A
blocked removal prints the refusal and its repair first, then the plan as
counts per action and kind; `--detail` also lists each path after them. A
blocked commit of `kit add` or `kit remove` exits 1, and a blocked removal
commit records nothing (a blocked preview exits 0). Removal retires the
kit's definitions that are still live, and its preview says they cannot be
added back in this release (or `retires nothing`): a retired definition
refuses revival (`revival_refused`), so a later `kit add` that would re-add
one refuses, once per kind with a count. After a removal `orient` no longer lists its
retired SubjectKinds, even where a kept pair-endpoint ClaimType still names one. Removing a kit that is not installed
refuses with `cruxible.kit.not_installed`, naming the installed kits.

`kit build --file PATH` (repeatable) copies a plain file, such as `README.md`
or a reference page, into the kit at its path relative to the workspace root
and lists it in the manifest's `files` with its sha256 and role; like the
automation template it is outside the release's content digest and is never a
definition. A missing file, a path outside the workspace, a hidden or reserved
kit path, or the automation template's own path refuses
`cruxible.kit.file_refused` with its repair, before the build runs.

Kit build, status, add, and remove are CLI, HTTP, and SDK operations. HTTP endpoints include
`POST /{instance}/kits/build`, `GET /{instance}/kits`,
`POST /{instance}/kits` and `POST /{instance}/kits/remove`.
SDK: `read_kit_directory`, `write_kit_directory`, `stage_kit_providers`,
`read_kit_build_files` and `add_kit_files` (what `--file` does) in
`cruxible_client.kits`, with the matching `CruxibleClient` methods.

## document

~~~text
cruxible document propose --envelope FILE|- --name NAME [--dry-run|--commit] [--at OID] [--json]
cruxible document propose --template
~~~

`document propose` is the only Document subcommand; Documents are read through
the general reads:

| To | Run |
|---|---|
| list accepted Documents | `cruxible orient --section documents` |
| read one Document's envelope | `cruxible get Document:NAME` |
| read its body | `cruxible get Document:NAME --detail body [--range a:b] [--output FILE]` |
| explain it | `cruxible get Document:NAME --detail why` |
| read its revisions | `cruxible get Document:NAME --detail history` |

`--detail body` answers one page of at most 64 KiB; `--range start:end` reads a
byte range, and `--output FILE` writes the body's exact bytes to a new file,
paging past the cap.

A Subject is an identity-only referent named by its canonical `kind/name`
address, the spelling the SDK, claim objects, floor profiles, and `get` all
use. `cruxible get KIND/ID` renders the Subject's own facts and how many live
Claims point at it (`incoming_count`); `--detail incoming` pages those Claims:
each live Claim whose subject-valued object is this Subject, naming the
asserting Subject, the predicate and the Claim id, in Claim id order (`--limit`,
default 20; `--cursor` continues). A relation is stored once, on the asserting
Subject, so this is what answers "what touches this package" from the object
side; each page reads only its own rows of the object index. A pair Subject's
card lists its `ends`, and an end's card the pairs naming it (`pairs`, paged by
`--detail pairs`); see Pair Subjects.
`--detail history` reads the Subject's revisions.

## claim-type

~~~text
cruxible claim-type retire PREDICATE... --because TEXT [--reason superseded|was-wrong|was-rescinded]
  [--dry-run] [--no-accept] [--json]
cruxible claim-type migrate REQUEST_FILE|- [--dry-run] [--no-accept] [--json]
~~~

Read the accepted ClaimTypes with `cruxible orient --section
claim_types`, one ClaimType with `cruxible get ClaimType:PREDICATE`. Declare or
edit ClaimTypes through the vocabulary file (`cruxible vocabulary plan` /
`apply`), through `cx.tx(...)` (`tx.schema(...)` / `tx.add_definitions(...)`),
or through `cruxible write` (`definitions` with `kind: "claim_type"` or
`kind: "claim_type_succession"`).

A ClaimType is the governed interface a predicate must satisfy before any Claim
may state it. A new ClaimType states `predicate` and `cardinality`; `value`
declares its native Contract field type and defaults to `string{max_len: 256}`.
`allowed_subject_kinds` defaults to the predicate prefix. Every other field has
a default: `permitted_roles` of `[default_role]` or `[normative]`, one rule
admitting the writer's own words and workspace file and section citations (none
when `evidence_requirement` is `captured`), plus the shaped contracts listed in
`evidence: [CONTRACT, ...]`, no admission requirements, and supported, current
resolution. An edit of a held predicate states only what changes; an omitted
field keeps its accepted value. A proposal lands when policy and the caller's
tier allow (`--no-accept` only proposes), and an edit carries the Claims that
use the field to the new version.
`evidence: [CONTRACT, ...]` is the short form of a field's rules: each shaped
CaptureContract listed is admitted for the field's permitted roles (directly;
derivationally for `derivation`), about the Claim's own Subject. Workspace file
and section citations need no entry: they are admitted wherever own words are,
that is on every field whose `evidence_requirement` is not `captured`;
`captured` means a shaped payload under a declared contract, so a file quote
does not satisfy it. `evidence` and `evidence_admission_policy` exclude each
other. In the full rule form a rule names contracts in `capture_contracts`: a
bare name, or `{contract: NAME, logical_sources: [SOURCE]}` to require a
recorded source label. Empty or omitted `logical_sources` accepts any source;
CAS evidence requires an unrestricted entry. A rule admits evidence captured
under every accepted version of its contracts, so improving a contract through
a compatible successor needs no ClaimType change. A new rule never names one
workspace file's own contract (`CaptureContract:cruxible.foreign-source.NAME`:
`cruxible.claim_type.per_file_evidence_rule`) or only a capture-contract family
(`cruxible.claim_type.family_rule_not_authored`); `kit build` refuses a
per-file rule too. A rule an existing ClaimType already holds is kept when the
field is edited. `anticipated_source_ids` is retired and refuses with a repair
naming `evidence`. The writer's own words are named
`CaptureContract:cruxible.coordinator-self-source-v1`; the stored spelling of a
contract name is accepted too. Durations (`stale_after`,
`unsure_hold_for`) take ISO 8601 (`P30D`). The input command lowers the tagless form
and returns nonblocking policy/source lint beside the proposal, among it
`cruxible.claim_type.permitted_role_unadmitted` (a permitted role no evidence
rule admits, so every write in it lands `uncovered`) and
`cruxible.claim_type.field_name_reserved` (a field name that collides with a
read column). Three modelling hints come with it, never refusals:
`cruxible.claim_type.field_restates_ledger` (a field named for what the ledger
records about every Claim: `decided_by`, `updated_at`, `reason`,
`recommendation` and the like), `cruxible.claim_type.string_holds_prose` (a
string with no pattern bounded above 200 characters, other than the default
`string{max_len: 256}`: prose belongs in a
Document section the Claim cites) and
`cruxible.claim_type.enum_members_name_things` (an enum member that looks like
a version, a date or an identifier, which names a thing that is better a kind
and a `subject<K>` field). A write's preflight (`cruxible write --dry-run`,
`cruxible write`, `tx.commit(dry_run=True)`) returns the same lint for every
ClaimType it defines, each warning naming its definition in `artifact`. Expert proposals, migration preflight and submission, and SDK cold-dependency
preflight deliver the same typed lint; advisories never enter candidate identity,
the approval frontier, or its certificate. `migrate` atomically succeeds the
ClaimType and disposes every dependent the request names; it never authors
retirement decisions from diagnostics. A submitted migration lands when policy
and the caller's tier allow, like a change set (`--no-accept`, or `accept:
never` in the request, keeps the proposal).

`retire` retires one or more fields as one change set: each successor is the
accepted ClaimType marked retired, and each field's live Claims retire with it
under `--reason` (default `superseded`); retired Claims and Documents in the
closure are carried. It lands when policy and the caller's tier allow. The
change-set member is a `claim_type_succession` with `retire_dependents: REASON`;
the SDK spelling is `tx.add_definitions(ClaimTypeSuccessionInput(..., retire_dependents=...))` inside `cx.tx(...)`.

Cruxible ships builtin ClaimTypes, and a new instance starts with every one of them.
`semantic.alias` states another name a Subject is known by (any kind; many
values; stored in the canonical form `nfc, casefold, collapse_whitespace,
trim`). `semantic.distinct_from` states that its object Subject is a different
thing from its subject, whatever names or keys they share (any kinds; many
values): `duplicates` never groups the pair. An instance created before a builtin shipped adopts it via
`cruxible write` (or MCP `cruxible_write`) with a `claim_type` definition, or
the SDK (`tx.add_definitions(ClaimTypeInput(...))` inside `cx.tx(...)`).
Add an alias with
`cruxible add KIND/ID semantic.alias other-name --because TEXT`.

These Subject references resolve through aliases: a write's subject, a
Subject-valued value or `expect`, a Claim member's subject or object (a
Procedure item's included, before the live Claim it restates is looked up), a
compact query's `subject_id` or Subject-valued filter, a named query's entry or
`subject_reference` parameter, a `subject_reference` literal a QueryDefinition
compares (in a named query, a settle mandate's condition or a corroboration
requirement; the definition's stored bytes and digest are unchanged), a
ProcedureMandate's subject scope and fixed Subject parameters, and `inbox link
--subject`. Other text that happens to look like a reference is not resolved.
A condition or corroboration query resolves at the parent state it reads.
A reference `kind/id` resolves, in order, to the live Subject at exactly that
path; else to the one live Subject of that kind whose alias, under the
discovery normalizer, equals `id` (an alias naming several refuses
`alias_ambiguous` with each candidate); else to the retired Subject at exactly
that path. A kind with a single key also reads `kind/<text>` as "the Subject whose
key is `<text>`" (see Subject kinds below): one holder resolves, several refuse
`cruxible.subject.key_ambiguous` naming each. None leaves the entry point's own
rule in force (a write creates the Subject by key, a read refuses the unknown
reference). So merging Subject A into B --
alias B with A's id, then retire A (`cruxible retire KIND/A --with-claims`) --
sends every later reference to A to B.

A named query's Subject parameter takes any of the three spellings: the bare id,
`kind/id` or `Subject:kind/id`. The entry's Subject-id parameter selects by the
bare id (a `Subject:kind/id` of a kind the entry does not select refuses
`cruxible.query.parameter_type_mismatch`); a `subject_reference` parameter a
filter compares binds as `Subject:kind/id`, so a bare id there, which names no
kind, refuses with the same code and the repair to write `kind/id`.

For a minted kind, and a grandfathered one, a change may not create a Subject
that collides with a live Subject of its kind (a keyed kind is held to its key
instead; see Subject kinds below):
one whose id, canonical token or alias equals the new id's canonical token (the
discovery normalizer), whether accepted already or added by the same change (a
new alias, another new Subject). Retirements in the same change count: a Subject
or alias the change retires collides with nothing. The refusal is part of
candidate evaluation, so every route is held to it -- authoring and its Subject
drafts, write verbs, Procedure items and raw proposals alike -- at admission and
again at settlement against the parent it lands on
(`cruxible.subject.creation_collision`); authoring and writes also refuse it
early (`cruxible.authoring.subject_collision`, `cruxible.write.subject_collision`).
Name the existing Subject, add an alias to it, or assert `semantic.distinct_from`
between the two in the same change, which exempts exactly that pair. History
accepted before the rule is not refused again on recovery replay.

`migrate` is the operator form of a ClaimType succession: one vocabulary change,
built from a request file, with nothing else in the generation. The agent form is
the `claim_type_succession` definition member under `cruxible write`, which
lands the succession in the same generation as the Claims that speak the new
vocabulary and adds one disposition the operator form has no use for --
`re_author`, whose successor is a sibling Claim member of the same set. Both
paths build their candidate with the same function, so neither can drift from
the other's law.

A ClaimType has one format, `cruxible-claim-type-v11`, with identity evidence
rules (`cruxible-claim-evidence-admission-policy-v4`); every authoring path
writes it: `cruxible write`, `cx.tx(...)`, `authoring_example(...)` and
definition members. A rule that names an exact contract digest no accepted
contract version carries is refused, never authored as an exact-digest rule.
Accepted state under an earlier ClaimType format is not read: such an instance
reseeds (see [Upgrading](upgrading.md)).

A ClaimType states a `description`, `member_descriptions` for a literal enum, a
`default_role` a write takes when it names none, an `evidence_requirement`
(`none`: the Claim's own origin supports it; `self`: the evidence rules decide;
`captured`: a Capture under a declared contract is required) and a
`revision_evidence` rule (`replace`: a revision that changes its statement keeps
exactly the evidence it cites; `accumulate`: it keeps everything its
predecessors cited). A revision that states the same thing again keeps its
evidence either way, and a carry never loses backing. A re-bind
(`cruxible rebind`) is the exception under either rule: it replaces the
drifted citation it names with the new one, and keeps the rest. The same statement,
citation role and origin, under the same verified Capture contract and observed
content (the same file bytes, the same fetched body, the same words), changes no
Claim; its observation is recorded separately. No revision, no
citation growth, no proposal. A new association on already-cited content
(another role, origin or Capture contract) is kept as a revision. On new
content the Claim's evidence is refreshed by revising it. A Procedure item that
names no Claim to revise but restates a live one (its Subjects resolved through
aliases first) targets that Claim's lineage, never a second Claim of the same
statement.

A run's fetch that reproduces a Capture already held -- the same contract,
source, request, selector, exact bytes, producer binding and derivation inputs
-- reuses that Capture instead of storing a new one; its envelope's
`observed_at` says when those contents were first observed. A reused Capture
is not a new landing: Capture-landing Triggers and source tallies count new
Captures only. A held Capture whose envelope or body was recorded missing,
damaged or erased is never reused. Each acquiring call records its fetch once,
as one content observation keyed by the contract and observed content of every
member it fetched, new or reused, with the earliest and latest instants its
members were observed; nothing is recorded per Claim. A Claim citing a Capture
of one of those contents under its contract reads that observation as its
freshness, whichever run's item (if any) restated it.

Each extract step also records its whole extracted row set as one row
observation: every record is a row identified by its Capture's contract and
logical source, its record key and its typed values (never where in the
document it sat), and the set is the same whatever bytes carried the rows. A
Claim produced from an extracted record reads the latest observation of a row
set holding its row as its freshness. Nothing is recorded per Claim: the same
rows in new bytes are one head update. An absence is the exception for now:
every complete run reconfirms each held absence with one small per-Claim
record, observed at that run's call, which is what its freshness reads (a
shared observation of its first page says nothing about the rest of the
enumeration).

So an item restating a live Claim on the Capture it cites, on another Capture
of the very content it cites, or on a record whose row this run's extract step
observed, changes nothing and records nothing: a claims terminal whose every
item is such a restatement has no item at all, prepares no intent, and
journals one short record whose counts say how many items restated accepted
state (the node summary's `no_op`). An item whose record's row changed while
the Claim's value and record key did not (another field changed) is an
unchanged child of the terminal (`playbill-terminal-egress-child-receipt-v3`:
the Claim's path, its current artifact digest, the re-observing Capture and
when it observed the content; `unchanged` on the run's terminal child),
counted `re_observed`, and recorded as a per-Claim re-observation: sized by
the change. A terminal whose every item is unchanged completes with no
proposal and no authority exercised: its receipt
(`playbill-terminal-egress-unchanged-receipt-v1`) reports every child
unchanged. Such a terminal journals its `prepared` intent before delivery like
any proposal terminal: a run that dies around delivery is finished by startup
recovery, which re-derives and checks the unchanged children, records their
re-observations idempotently, emits the unchanged receipt and finalizes the
attempt.

An observation counts for freshness through the content it observed. Under a
ClaimType's `evidence_freshness.stale_after`, a cited Capture expires at the
latest instant its contract and content were observed -- its own
`observed_at`, the greatest earliest member instant among the calls that
observed that content or the row or enumeration the Claim depends on (an
older call recorded later never moves it back), or a per-Claim re-observation
-- plus `stale_after`. Only observations
recorded by the evaluation instant count, so a verdict evaluated at an earlier
instant reproduces byte for byte and its committed expirations still verify.
The recording instant is the daemon's live wall clock, owned by the store:
every path (a direct write, a manual run, explicit or armed dispatch, each
nested level, recovery) records through it, never through a run's frozen
evaluation clock, and a call observed after that instant records nothing. The
durable recording stamp is that instant raised to the previous record's when
the clock has gone back: that one value is the journal record's `recorded_at`,
so records append in recorded order by construction, a rebuild reproduces the
projection exactly, and a journal out of recorded order is refused as corrupt
(`cruxible.claim.reobservation_journal_corrupt`). The latest applicable
observation of a cited contract and content is read with a few seeks per
observing Procedure call at the evaluation instant, however long its history
(kept in full for audit), however many runs observed it, or however many
different result sets held it. A prediction settles on the predicted Claim
version's own per-Claim re-observations, never on a shared content or row
observation. An observation
that set an expiry is named in
the verdict's `freshness_expirations` entry (`reobserved_by`,
`reobserved_at`). A Capture's minimum retention counts from the latest
instant its contents were observed, not its envelope's first observation. A
Procedure's unchanged item whose Claim was retired, or whose Capture does not
verify, after the run's base keeps its receipt child, names the refusal
reason, and records nothing for it.

A write that restates a live Claim on a new Capture of content it cites
records a per-Claim re-observation -- its Claim, its Capture, the contract,
the observed content and when it observed it -- when, at the current head read
under the record's own lock, the Claim is live, the restating Capture is
daemon-admitted and verifies there, it observed exactly the content of a
Capture the Claim cites under the same contract, it is not that very Capture,
and it was not observed after the record is made. The record is not a Claim
revision and moves no generation; a record already made stays readable
whatever later happens to its Claim. Anything else is refused
(`cruxible.claim.reobservation_refused`) and refreshes nothing. Re-observing on a schedule (say hourly, under a longer
`stale_after`) keeps a Claim current without revising it. Through `propose
--input` a new ClaimType takes `self` and `replace`. An edit follows JSON
merge-patch against its predecessor: a field left out keeps the predecessor's
value, and an explicit `null` clears `description`, `member_descriptions` or
`default_role`. Inherited member descriptions of values the edited enum dropped,
or an inherited default role the edit no longer permits, are refused by name
rather than dropped.

A ClaimType's `canonical_form` is an ordered list of named transforms
every literal value of the predicate is stored and compared in. The closed set:
`nfc` and `nfkc` (Unicode normalization; name at most one), `trim` (drop leading
and trailing whitespace), `collapse_whitespace` (every whitespace run becomes
one space), `casefold` and `upper` (Unicode case folding or uppercasing; name at
most one) and `strip_punctuation` (drop every Unicode punctuation character).
`casefold`, `upper` and `strip_punctuation` change how a value reads, not only
how it is spelled. The canonical value is the fixed point of applying the list
in order (at most 8 rounds; a form that has not settled by then refuses), and
every string inside a JSON array or object value is canonicalized the same way
(object keys are not). Every write path stores the canonical value (the raw spelling
stays in the evidence the Claim cites), and the Claim law refuses a stored
literal that is not canonical. Enum membership is checked after
canonicalization, so every enum member must already be canonical. A query,
`expect`, an enum check or a QueryDefinition comparison canonicalizes its
operand by the same predicate's form first. A new ClaimType's form is `[]` (no
transform) unless the input names one; an edit that leaves it out keeps the
predecessor's form, and `null` states no transform. Changing
the form is a governed ClaimType succession: a dependent Claim whose stored
value is not canonical under the new form is re-authored, not carried.
Canonical forms apply where values become Claims. A Procedure's propose and
settle terminals put each item's literal in its ClaimType's form before taking
the item's identity, so two spellings of one value are one statement and a
restatement of a live Claim finds it. Inside a Procedure -- shaping, joining,
filtering and deduplicating items -- values compare exactly as produced, since
those items name no predicate; case-insensitive deduplication there belongs in
a provider step.

A CaptureContract successor must preserve its shape, replay promise, grade,
components and retention policy; it may raise its byte budget. A breaking change is a new contract identity. A
contract cannot be retired while live evidence rules name it, and cannot move
while exact-digest rules or ResolutionContract windows still name its previous
version; the refusal names them.

## claim

~~~text
cruxible claim attest CLAIM_ID --support|--contradict|--unsure [--because TEXT]
  [--evidence-file PATH#ANCHOR | --section FILE#Heading/Path [--own-words] |
   --capture CAP-… | --evidence-contract NAME] [--workspace-root DIR]
  [--valid-until TS] [--json]
~~~

The evidence options are `cruxible set`'s: `--because` cites your own words
as a self-source Capture, and one of `--evidence-file`, `--section` (with
`--own-words`, the section's text is your own words), `--capture` or
`--evidence-contract` cites evidence. The daemon makes or resolves those
Captures at its head and the attestation signs them; with none, it cites the
Claim's own evidence. It stays a signed append: nothing is proposed.

`claim attest` prints what it recorded (stance, Claim, time and event) and
whether it counts toward the verdict, for example `counts toward verdict: no
(cites no Capture)`; `--json` prints the structured append result. A recorded
attestation counts only through the ClaimType's consequence policy. With no
policy, `next` resurfaces each principal's standing contradiction of a live
Claim as `claim_contradicting_evidence_available` (detail `attestation_basis`
`examined_existing`), whose repair revises the Claim (`cruxible write`),
with retiring it as the alternative; the verdict does not
move.

Claims are read through `cruxible query`, `cruxible get` and `cruxible orient`.
`cruxible query KIND --select P --claims` is the status table: each
cell names its Claims with their ID, value, verdict, resolution status and
role, for every Subject of `KIND` (narrow with `--where 'subject_id in a,b'`);
`--status overturned --status ineligible --status retired` adds the Claims
resolution set aside or that were retired. A query lists a kind's live Subjects;
`--status retired` also lists its retired Subjects, and every row then states its
Subject's `lifecycle` (`live` or `retired`). `cruxible get CLM-...`
reads one Claim's card; `--detail why` its verdict with the law evidence and
source handles it was computed from (and, when a Procedure proposed the
accepted revision, `reason`: that item's own rationale and the run and terminal
that proposed it), `--detail history` its revisions, and
`--detail proof` its verdict and cited Captures (`--detail proof-full` the full
envelope and facts). `orient` counts Claims by status
under `artifacts.claims`, from the `next` worker's facts when they are current
at the read's coordinate and instant, else derived at the read.

Acceptance fixes the reason's admission identity in the signed generation.
Later proposals with identical content keep their own reasons without changing
an earlier generation's history or floor entry. Generations accepted before
this identity was recorded retain the unique candidate-and-actor lookup.

Claims are written through `cruxible set`, `add`, `retire` and `write` (with
optional `definitions`). `cruxible retire` retires a Claim with its
complete dependent Claim closure in one change set. When a Claim shares anything
with a retired Claim, `get CLM-... --detail why` also carries a
`retirement_context` section. It is review context, not queue work, so `next` does not
report it. It lists each retired Claim the Claim shares a capture, an exact
external source, or a same-version cited span with, with the relation kind, the
shared capture, and the retired Claim and citation witnesses. It is read from
accepted state alone, like the rest of the explanation.
A real dependency on a retired Claim stays a `claim_dependency_stale` row in
`next`. The row names each stale input: an `end unobserved` line names the
pair end that lost its last observation (a package an import no longer lists)
and the retired observation; an `input changed` line names the upstream Claim.
Its repair retires the dependent Claim (`cruxible retire CLM-... --because`),
with a `get` of each end or input beside it; revising the Claim from current
inputs, or observing the end again, also clears the row.

`attest` signs that the caller examined the current exact Claim. `--unsure` is
how an agent leaves contested state contested instead of forcing a judgment it
is not confident in: it holds the Claim's rows in `next` (see below) until what
the agent examined changes. `--valid-until` ends the attestation, and with it
the hold.
`get CLM-... --detail proof-full --json` carries the typed statement (subject,
predicate, object, role, qualifier, lifecycle, predecessor digest) in its
top-level `statement` field alongside the canonical envelope.

An interrupted Claim-attestation append needs no repair command: the next
attestation read or write (in the same daemon, or the first after a restart)
rolls the sole durable unpublished event forward, and refuses as corrupt rather
than choosing between ambiguous histories.

## Definitions and Subject kinds

All governed definitions (SubjectKinds, ClaimTypes, Contracts, Capabilities,
CaptureContracts, Procedures, Lines, Triggers, ProcedureMandates, Runbooks,
QueryDefinitions, Sources, and policies) submit through the single unified
write surface: `cruxible write PAYLOAD|-` (with a `definitions` list alongside
optional `changes`), MCP `cruxible_write`, or Python `with cx.tx(because=...) as tx:`
(`tx.schema(...)`, `tx.add_definitions(...)`, and `tx.stage(pipe, ...)`).
`--dry-run` checks without submitting; `--no-accept` keeps the proposal open
for review. `cruxible write --schema` prints the full JSON schema for every
accepted change and definition member.

A `capture_contract` definition accepts `{kind: "capture_contract", name: "catalog.fetched",
shape: "http_response"}` (with optional `grade`, `replay`, `retention`, `erasable`,
`max_bytes`, and `selector_privacy`; omitted edit fields keep accepted values).
`approval_policy` and `procedure_runtime_policy` must be submitted alone in
`definitions` (never mixed with other members).

When citing workspace files from `cruxible write` or `cx.tx(...)`, pass
`evidence: {"kind": "file", "file": "PATH#ANCHOR"}` or `FileEvidence(...)`:
the client reads the file beneath the workspace root, derives commitments, and
submits them atomically with the write.
minting a citation `next` and coverage never match. An evidence-only catalog
entry (`name` and `locator`) is enough.

A Claim input names the Claim it revises with `revises`, a Claim ID; omit it
to state a new Claim. `authoring_example("claim-revision")` builds one in Python. The three
attestation examples (`claim-cite-supporting-evidence`,
`claim-adjudicate-contradicting-evidence`, `claim-adjudicate-unreviewed-evidence`)
revise the Claim named by `claim_id` to cite the Capture named by
`capture_digest`, and require both.

**Intent retention.** A local daemon keeps an authoring intent only while it is
in progress. Only unsubmitted drafts expire, after a day untouched; submitted work
stays available until it finishes. A finished intent (accepted, superseded or
terminal), including one accepted through its proposal, is reduced to a receipt of
its final state, and the 16 most recent receipts are kept, so a retried `submit`
or `status` still answers. Read older results from accepted state. Set
`CRUXIBLE_AUTHORING_INTENTS=durable` on a managed daemon to retain every intent's
full event stream.

**Read receipts.** A local daemon records no read-touch (consumption) receipts:
`CRUXIBLE_CONSUMPTION_RECEIPTS` defaults to `off`, so reads write no receipts. Set it
to `on` on a managed daemon to record one receipt per served artifact. Receipts
feed `audit`'s reader counts.

One authoring intent is one changeset. The tagless `change_set` input carries
any mix of members -- `claim`, `claim_type`, `claim_type_succession`,
`claim_retirement`, `subject`, `subject_kind`, `subject_succession`,
`query_definition`, `procedure`,
`procedure_mandate`, `acquisition_policy`, `line`, `trigger` -- and the whole intent
lowers once, proposes once and admits or refuses together, typed to the member
index that offends. `approval_policy` and `procedure_runtime_policy` are the
two exceptions: the member union parses either, but a change set carrying one
refuses whatever else it holds, so author each as its own singleton input. A
Claim member may name a Subject a `subject` member of the same set creates, define
the ClaimType it needs, and retire a Claim the set does not otherwise touch. Two sibling Claims contending for
one cardinality-one slot are un-authorable in a single set by construction, not
merely unrepaired: dispositioning one needs the other's Claim ID, which the
daemon mints only at create from the already-frozen payload, so that refusal's
repair is to merge the two decisions or split the set. `cruxible write --example`
prints a mixed write file, and `authoring_example("claim-type-succession")`
prints a vocabulary evolution.

A `claim_type_succession` member succeeds an accepted ClaimType and settles its
whole reverse-pin closure in the same generation. Members lower in dependency
order -- definitions, then successions, then Claims, then retirements -- so a
Claim member after a succession is lowered under the successor vocabulary and is
never one of its dependents. A set cannot define a ClaimType and succeed it:
both members author the same artifact path, and the set refuses
`cruxible.authoring.change_set_member_path_collision`. The
`successor` is a whole ClaimType naming its predecessor by identity and pinning
that predecessor's exact digest; `dependents` is the exact closure computed over
the staged tree. Each dependent takes `successor` (carry it, re-pinned),
`retire` (a tombstone, with `claim_retirement_reason` `was-rescinded` for a
rescission, `was-wrong` for a statement that was false, or `superseded` for the
ordinary case of a statement that stood under a shape a later ruling replaced)
or `re_author` (a sibling Claim member of the same set, naming that
Claim again under the successor, named by `successor_claim_id`). A successor
that changes `object_kind` refuses `successor`
for any live Claim dependent. `cruxible claim-type migrate` is the
operator form of the same law and builds its candidate with the same code.

There is no semantic member ceiling; how many
changed members one daemon will receive in a single submission is the operator's
`max_changed_members` bound in `daemon/proposal-receive.json`. Settling a change
set additionally requires it to fit under the advertised change-set record
ceiling described there, which preflight checks before lowering anything.

The authoring coordinator owns stable identities, timestamps, bases, and proposal
references. `compile` creates or updates an intent and performs a binding preflight;
`preflight` and `submit` advance an unsubmitted refused intent to the current
accepted coordinate when it checks clean there; `submit` is idempotent and never supplies approvals. `status` reports the remaining
approval or activation conditions without impersonating the actors who own them.
`bind --occurrence N` counts matching anchors in ascending byte-offset order and
selects the 1-based `N`th match. The resulting selector records the total number
observed while its start/end bytes name the selected occurrence; multiple matches
are therefore truthful input metadata, not an unresolved selection.
Use `authoring_example("claim-subject-relation")` for a subject-valued Claim such as
`sec.vulnerability/<cve> → sec.vuln.affects_package → sec.package/<package>`.
Both endpoint Subjects must already be accepted and admitted by the ClaimType.
A projection block's marker grammar is a page-level shape rather than an
authoring one, and it is documented under `cruxible block`. Nothing composes it
for a caller any more: the marker must start in column zero, blocks cannot
overlap, nest, or repeat an id, and marker-looking text inside a Markdown fence
is not a declaration.

### Subject kinds and creation

Cruxible names every new Subject; an author never chooses its id. A **SubjectKind**
(`subject-kinds/<kind>.json`, read with `cruxible get SubjectKind:<kind>`, shown
as `identity` per kind in `orient`) declares how Subjects of one kind are named:

- **keyed**: `keys` lists one or more key ClaimTypes (by predicate, in key order),
  each a live ClaimType about that kind only, literal and one-valued, that
  states a `canonical_form` (`[]` for none), accepted in the same change or
  earlier; `uniqueness` is `unique` (a key names one
  Subject) or `hint` (a key usually does; a further holder is made only on
  purpose). The id is the readable rendering of the canonical key: each part
  NFKC-normalized and lowercased, every run outside `[a-z0-9.]` turned into `-`
  and trimmed, composite parts joined with `--`, an `x` prefix when it does not
  begin with a letter (a Subject id always does, so a release keyed `0.5.0` is
  `x0.5.0`; the key still names it, and the write's outcome says so),
  `x-<8 hex>` when nothing readable is left. When a
  different key already renders to that id, or a live alias already names it,
  the later Subject takes `<id>-<8 hex of its key digest>`: a new id never
  shadows an existing alias.
- **minted**: `{"minted": true}`; core mints `sub-<32 hex>` from the change and
  the member.

**Identity normalizers.** Each key part also takes an identity normalizer, from
a fixed core set and pinned by version, given as `normalizers` (by key
predicate or its last name; a part not named takes `none@1`, written out in the
artifact and shown on `get SubjectKind:<kind>`):

| normalizer | what it does (version 1) |
|---|---|
| `{"normalizer": "none", "version": 1}` | the value as it is |
| `{"normalizer": "lowercase", "version": 1}` | NFC, Unicode lowercase, NFC |
| `{"normalizer": "pep503", "version": 1}` | a PEP 508 package name in PEP 503 form (`Django_REST` is `django-rest`); anything else refuses |
| `{"normalizer": "purl-type", "version": 1, "identity": "package" \| "package_variant"}` | a package URL in canonical form, parsed by the purl-spec rules (a malformed percent triplet, qualifier key, type or encoded `/` refuses); a component is lowercased exactly when its purl type definition declares it case-insensitive (for example github, deb and composer namespace and name, the rpm vendor, the pypi version), pypi names take PEP 503 form, and every other component keeps its case (npm scopes and names are case-sensitive); `package` drops the qualifiers (`?arch=amd64` and `?arch=arm64` name one release), `package_variant` keeps them sorted |

A key part's canonical value is its ClaimType's `canonical_form`, then its
normalizer; its key Claim states that value, and two raw keys with one canonical
value name the same Subject on every route (`kind/<text>`, writes, authoring,
Procedure extracts). A value the normalizer cannot read (a malformed purl, a
purl stating one qualifier twice) refuses `cruxible.subject.key_invalid`; a key
Claim stating a non-canonical value refuses `cruxible.subject.key_not_canonical`.
A normalizer other than `none` needs a string key ClaimType, and a lowercasing
one cannot follow an `upper` canonical form. There is no configurable
normalization. Changing a part's normalizer (or its version) is a SubjectKind
successor that re-keys explicitly: the same change re-authors every live key
value the new rule re-spells (`cruxible.subject_kind.rekey_unhandled` names the
ones left), and under `unique` two Subjects the new rule gives one key refuse
`cruxible.subject.key_conflict` (alias and retire all but one first). No
Subject's id moves.

Every new Subject's id is checked against how core assigns it, at admission,
readmission and settlement. A keyed first holder's id must be the rendering of
its key (disambiguated against the parent). A minted Subject, or a further
holder of a `hint` key, records the operation and member that created it
(`assignment`), and its id is a digest of the two. When core lowers a stored
authoring intent, or a Procedure terminal delivers, it records each creation
member's actual outcome for that operation: its kind, canonical key, rule
(`first_holder`, `further_holder` or `minted`), whether it `created` a Subject
or `reused` one, and the id it assigned. A minted or further-holder Subject is
admitted only when that record holds an equal `created` entry -- the same
member, kind, key, rule and id. A recorded hint creation authorizes only the
id and canonical key core assigned to that member; a reused member authorizes
no new Subject. An invented or copied binding, one moved to another key or
kind, or one from a preview (never recorded) refuses
`cruxible.subject.id_not_assigned`: a raw proposal creates only keyed first
holders, and minted and further-holder Subjects are created through authoring
or a Procedure. Rebasing or readmitting a proposal does not change its
operation's record, so its bindings stay valid. A successor may not change its
`assignment` (`cruxible.subject.assignment_changed`).

A new Subject must be of a declared kind on every route -- authoring, writes,
Procedure items, settle, raw proposals -- or the change refuses
`cruxible.subject.kind_undeclared`, naming the SubjectKind to author. Subjects
of a kind accepted before it was declared (or whose SubjectKind was retired)
are grandfathered: readable, claimable and retirable (`cruxible retire
KIND/ID --with-claims`, or a `subject_succession` member), never created
again. `cruxible next` lists each kind with live
Subjects and no SubjectKind (`subject_kind_undeclared`) with the SubjectKind to
author.

A `subject` member creates one Subject by its kind and key, and the result
reports the id:

~~~json
{
  "kind": "subject",
  "subject_kind": "dev.decision",
  "key": {"slug": "Ship It"},
  "rationale": "We decided to ship."
}
~~~

`key` maps each key ClaimType (by predicate, or by its last name under the kind)
to its value, or is the bare value for a one-key kind; a minted kind gives none.
Each key part becomes a Claim citing `rationale` as the author's own words.
A key Claim core writes as part of creating its Subject -- on every route
below -- is covered by the creation itself: it is supported on its own origin
whatever it cites, so a key ClaimType needs no evidence rule (the example below
declares none) and a Procedure mandate needs no namespace entry for it. Only
those key Claims, only at creation: a later revision of a key Claim is judged by
its ClaimType's evidence rules like any Claim. The creation itself stays
governed as before (a declared kind, core's id, unique keys). The acceptance law
is `playbill.claim.v2` (revision 10), and every accepted generation is verified
by the exact law it recorded.
Creating by key is one rule on every create-by-key route (a `subject` member,
the write verbs' `kind/<text>` on a one-key kind, a Procedure Subject item, a
settle): no live Subject holds the canonical key -- create it; exactly one does
-- resolve to it and create nothing; two or more -- refuse
`cruxible.subject.key_ambiguous`, naming them (name one by id). The holders are
read with the change itself overlaid: a sibling retirement, a key Claim the
change adds, revises or retires, counts. Keys compare by their canonical typed
encoding (`true` is not `1`), through a whole-key index, so a composite key is
one lookup. `create_new:
true` makes a further holder of a `hint` key, named `<rendering>-<8 hex>` from
the change and member; assert `semantic.distinct_from` between the two in the
same change. It is refused on a `unique` kind
(`cruxible.subject.create_new_refused`). A Claim member (as its subject or a
Subject object) names a Subject the same set creates by that creation member:
the SDK's `cx.new_subject(kind, key=...)` returns a pending reference to the
member, and core resolves it to the path it actually assigns or reuses. No
address is predicted from raw values; a reference to no creation in the set
refuses `cruxible.authoring.subject_creation_unresolved`.

A Claim's `subject`, or a Subject-valued `object`'s `subject`, may also name the
Subject by its kind and key, one part or several, as a Procedure v3 item does:

~~~json
{
  "kind": "claim",
  "subject": {
    "subject_kind": "security.assessment",
    "key": {"release": "R1", "cve": "CVE-2021-44228"}
  },
  "predicate": "security.assessment.status",
  "object": {"kind": "literal", "value": "open"},
  "role": "observation",
  "rationale": "Triaged.",
  "source": {"kind": "self_source", "body": "open"}
}
~~~

Each key part is read in its key ClaimType's canonical form. It resolves when
the set is lowered: to the Subject a `subject` member of the same set lands on
when that member carries the same key, else through the common resolver over
the base (exact live id, alias, key, exact retired id for a one-key text). No
holder refuses `cruxible.subject.key_missing` (add a `subject` member creating
it), several `cruxible.subject.key_ambiguous`, and a reference the same set's
own identity changes (a key or alias Claim it adds, revises or retires) would
resolve differently refuses `cruxible.authoring.identity_reference_unstable`
(put the identity change and the reference in separate sets). Authors never
predict a rendered id, composite keys included. The SDK takes the same
reference as `subject=` or `value=`:
`SubjectKeyReference(subject_kind="sec.package", key="Demo")` for a one-key
kind, or `SubjectKeyReference(subject_kind=..., key={...})` for a composite kind, from
`cruxible_client.contracts.subject_kinds`.

In an authoring change set, `sec.package/Demo Key` also resolves a Subject
a `subject` member of that set creates with key `"Demo Key"`. The key
ClaimType's canonical form applies, so spelling and case need not match the
assigned id. This works for both Claim subjects and Subject-valued objects;
an unknown reference keeps the repair to add its Subject to the same set.
Composite keys still use a mapping.

Naming a Subject by text resolves the same way on every route (reads, writes,
queries, creations): an exact live id, then an alias, then the canonical key
(none, one, several), then an exact retired id. An alias sits before the key
because an alias is an assertion naming exactly one Subject (a merge leaves
one behind); several alias holders refuse `alias_ambiguous`, several key
holders `key_ambiguous`. A creation skips the id steps: its text is a key, so a
coincidental id never resolves it. For example, with `dev.decision/original`
holding the alias `other name` and `dev.decision/other-name` holding the key
`other name`, a reference to `other name` (a write's `dev.decision/other name`,
a Procedure Claim item's `{"subject_kind": "dev.decision", "key": "other name"}`) names `original`, and so does a creation by that key: it
reuses `original` and creates nothing.

A Procedure terminal's Claim items name Subjects by key the same way, and are
held to one rule. Each reference is resolved once, against the admitted base
and the terminal's own Subject items: a key one of those items carries names
that item, and resolves to the Subject final shared lowering assigns or reuses
for it (its receipt reports that same Subject); any other key resolves through
the order above, over the base. After final lowering every reference -- a
Claim's subject or a Subject-valued object -- is resolved again by the same
resolver over the final candidate state, its aliases read exactly as accepted
state indexes them (a qualified alias is an alias too). If any names a
different Subject, or
a reference that named none (`key_missing`) would now resolve, the terminal
refuses `cruxible.procedure.identity_reference_unstable`, naming the reference
and both results, and proposes nothing. The repair is to put the identity
change (the alias or key Claim) and the references that depend on it in
separate runs or terminals. This holds for propose and settle terminals and
for recovery.

A unique key is checked where every change is judged, against the parent it
lands on with the change's own creations overlaid: a key-Claim revision, or a
second creation in the change, that would give another Subject an existing
unique key refuses `cruxible.subject.key_conflict`, and of two concurrent
changes creating one key the later is refused when it is evaluated against a
parent that already holds it. A kind that becomes `unique`, or is re-keyed,
refuses while two live Subjects share a key.

Migrating a kind whose ids are already readable slugs: declare it keyed by a
single unique slug, so `cruxible write` naming `dev.decision/<slug>` keeps
working (it resolves the Subject holding the slug, or creates it):

~~~json
{
  "kind": "change_set",
  "members": [
    {
      "kind": "claim_type",
      "claim_type": "<dev.decision.slug: literal string, one-valued>"
    },
    {
      "kind": "subject_kind",
      "name": "dev.decision",
      "keys": ["dev.decision.slug"],
      "uniqueness": "unique"
    }
  ]
}
~~~

`authoring_example("subject-kind")` builds a complete one. A `definitions`
`claim_type` member takes the full definition; alternatively submit the slug
field first in `definitions` (or `.cruxible/vocabulary.yaml` via `vocabulary apply`),
then submit the `subject_kind` member alone. Existing
Subjects keep their ids; give each its slug Claim (`cruxible set
dev.decision/<id> slug <id> --because ...`) so its key resolves to it.

A key ClaimType is part of every SubjectKind that names it. A ClaimType
succession or retirement that would break a live kind's key contract
(one-valued, live, literal, admitting the kind) refuses
`cruxible.subject_kind.key_claim_type_broken` unless the same change declares a
compatible SubjectKind successor. Changing a key ClaimType's canonical form
re-keys its Subjects: it refuses `cruxible.subject_kind.rekey_unhandled` while
any holder's key value would read differently, and `key_conflict` when two
holders would then share a unique key, unless the change handles them.

A keyed Subject's key Claims are its identity parts, not beliefs about it, so
they follow its lifecycle: retiring the Subject retires its live key Claims in
the same change (core adds them; nobody names them), which frees the key -- a
merge is an alias on the survivor plus the other Subject's retirement
(`cruxible retire KIND/ID --with-claims`), and a
later creation by the freed key creates a new Subject. A live successor of the
Subject carries its key Claims unchanged, unless the change revises them. Its
other Claims still close over it as before.
A key Claim carried through any number of successors, then retired with its
Subject or on its own, keeps the digest, backing and pins it was accepted with:
it names the version of that Subject's lineage it was accepted about, which
accepted history verifies at that Subject's path. A Claim retired this way
keeps naming the Subject version it was accepted about; the Claim acceptance law that admits that is `playbill.claim.v3`
(revision 11), and every accepted generation is verified by the exact law it
recorded.

### Pair Subjects

A plain relationship is a link: a Subject-valued ClaimType. A relationship
with typed facts of its own gets a **pair Subject**, keyed by its ends: a key
ClaimType may be Subject-valued (`subject<K>`, exactly one kind `K` other than
the pair kind itself, one-valued, normalizer `none`), and a SubjectKind keyed by
such parts is a **pair kind**. `security.exposure` keyed by `(component,
vulnerability)` holds a package-level justification; `security.app_exposure`
keyed by `(occurrence, vulnerability)` is a pair of a pair. A pair's existence
and facts never imply the link: authority stays on the link.

- A pair kind is `unique`. Its key Claims are links to the ends: each stores
  the end's Subject, so an alias or a re-key of an end never moves a pair. Its
  id joins its ends' ids with `--`. Literal and Subject-valued parts may mix.
- A Subject-valued part that is not one-valued, names no live SubjectKind or
  several kinds, takes a normalizer, or sits on a `hint` kind refuses
  `cruxible.subject_kind.key_claim_type_invalid`, as do pair kinds nested more
  than four deep. Kinds keyed into a cycle through Subject-valued parts refuse
  `cruxible.subject_kind.key_cycle`. Repair: key the kind by other ends, or by a
  literal part.
- `get SubjectKind:<kind>` says `pair: true` and lists each end's key ClaimType
  and kind (`ends`); `orient` lists the same per SubjectKind and spells a
  Subject-valued part as `<key>: subject<end kind>` in the kind's `identity`.
- `get` of a pair lists its `ends` (part, end `kind/id`, endpoint Claim) in key
  order, then its facts; a retired pair still names its ends. `get` of an end
  lists the pairs naming it per pair kind and part (`pairs`, five each, `more`
  when more may follow); `--detail pairs` pages them all. A pair is listed only
  when it holds a visible fact: a live, positive Claim that is supported and
  current at the read's instant, as a query reads by default. Pairs whose facts
  are all hidden (not yet effective, expired, stale, contradicted, or only a
  none) are counted as `hidden` instead. A card examines ten candidates per
  group, and a page at most twice its `--limit` plus eight; a page can list
  fewer rows than `--limit` while it says more follow, and its cursor continues
  after the last candidate it examined. Every page of one walk is judged at the
  first page's instant, which the cursor carries; a different
  `--evaluation-time` with that cursor refuses. A pair whose facts are all retired is a
  historical shell, which `--detail incoming` still reaches through its key
  Claims.

Creating. A write's `create` names each end as `kind/id` (an id, an alias or a
single key) or `{"created": label}` for an end the same write creates; ends are
created before their pairs, in one order shared with authoring and the
admission check. Create-by-key lands on the live pair holding the key.
`{"created": label}` naming its own create, directly or through other
creates, refuses `cruxible.write.key_part_self`. Repair: name another Subject,
or another create of the write. A pair kind is never named by bare key text:
name a pair by its id, by `{created}`, or by its structured key. An end named
by key text that several Subjects hold refuses `cruxible.subject.key_ambiguous`.
Repair: name the end by id.

Fixed for life. These refuse on every route (writes, authoring, Procedures,
raw proposals):

| code | refuses | repair |
|---|---|---|
| `cruxible.subject.key_endpoint_fixed` | an endpoint key Claim written after its pair's creation, revised, revived, or retired while its pair stays live | to move a judgment to other ends, retire the pair with its Claims and create the pair of the new ends |
| `cruxible.subject_kind.endpoint_declaration_fixed` | a pair kind's successor (a retiring one too) whose identity rule differs in parts, order, normalizers or uniqueness; a first Subject-valued part added to a kind that has any Subject, live or retired | declare a new kind (for example `security.exposure_v2`) and move each pair by an explicit retire and create |
| `cruxible.subject_kind.key_claim_type_broken` | a successor or retirement of a Subject-valued key ClaimType that changes its value type, cardinality or end kind while a kind it keys exists | keep the ClaimType's `subject<K>`, or key a new kind by a new ClaimType |
| `cruxible.subject.key_endpoint_retired` | a pair created over a retired end; an end retired while a live pair names it, unless the same change retires that pair | retire the pair with its Claims in the same change, or name a live end |

`cruxible retire END --with-claims` on an end of live pairs refuses
`cruxible.write.subject_referenced`, listing the pairs. Its repair is `retire
<pair> --with-claims` for each, in the same write (a pair of a pair before its
end); a pair's end is never re-pointed. Retiring an inventory is then one write
listing its app exposures, its occurrences and the inventory.

Procedures. A Procedure's claims step writes Claims about its row's Subject
only. A template with `on:` (a pair row acting on one of its ends' Claims) is
not supported in v1: authoring refuses it `cruxible.procedure.claims_on_deferred`
before any typing. Repair: drop `on:`, and write the end's Claim from a claims
step whose row is that end, or have an agent write it.

Queries. A hop names a pair by its ends: `{"e": "security.exposure{component:
c, vulnerability: v}"}` binds the one live pair of those ends, and `{"o":
"security.occurrence{component: c} with scope"}` binds every live pair of `c`
holding a visible `scope` (`!` makes either required; by default a missing
pair keeps the row). A whole-key hop names every key part; a `with` hop binds
exactly one Subject-valued part and a fact that is not a key part. Anything
else refuses `cruxible.query.pair_hop_invalid`, naming the parts the key
allows. These checks apply to a live query: a query retiring in the same change
as the kinds it walks (as in `kit remove`) is not checked against them.

Kits carry SubjectKinds (`subject-kinds/`) like the other definitions: `kit
add`, `kit upgrade` and `kit status` plan them, and a SubjectKind brings its key
ClaimTypes with it. A pair kind's Subject-valued key ClaimTypes are never
retired while the kind exists, retired or not, so `kit remove` keeps them.

Kits also carry governed Documents (`documents/`), such as the review
guidance that `guides` the kit's own ClaimTypes and Procedures: an owned
Document travels like any definition (digest, receipt, `--keep` and
`--keep-local-edits`), its `guides` links resolve in the same change set, and
its body sits in the kit directory at `bodies/<sha256 hex>`. `kit add` stages
each body in the daemon's body store first (as it stages bundled provider
files); a body that is not staged refuses
(`cruxible.kit.document_bodies_not_staged`) before anything is written. No kit
Document may take a receipt's path (`documents/kit-<id>.json`). Documents have
no retired state, so `kit remove` and a release that drops one leave it
accepted, as an immutable Contract version is; the plan's `keep` line says so.

## list

`cruxible list KIND --json` is an alias for `cruxible query KIND --json`.
It accepts all [query](#query) options, including filters and pagination.

## query

~~~text
cruxible query [KIND] [--where 'f=v'|'f!=v'|'f<v'|'f<=v'|'f>v'|'f>=v'|'f in a,b'|'f exists'|'f !exists'|'f~text']...
    [--contains TEXT] [--select a,b] [--follow field:alias]... [--follow-in field:alias]...
    [--order-by f|-f] [--status live|overturned|refused|retired]... [--claims]
    [--limit N | --all] [--cursor C]
    [--spec FILE | --name N --param k=v ... [--budgets JSON] [--receipt compact|full]]
    [--at GIT_OID] [--evaluation-time TS] [--json]
cruxible query NAME --param k=v ... [--budgets JSON] [--receipt compact|full]
~~~

`query` has no subcommands: it answers any question over accepted state in one
call, the same read as MCP `cruxible_query` and SDK `cx.query`. KIND is
a Subject kind or a definition kind: `ClaimType`, `Procedure`, `Trigger`,
`Line`, `SubjectKind`, `CaptureContract`, `ProcedureMandate` or
`QueryDefinition`; `--contains` alone searches every live Claim value across
kinds. A definition kind lists the accepted definitions of the ontology, and
costs the ontology's size: it never reads the Claims, Subjects or Captures.

- `query ClaimType` lists `predicate`, `subject_kinds`, `object`,
  `cardinality`, `members`, `description` and `evidence` (the CaptureContracts
  its rules admit); `--select` adds `role` (the role a write takes when it
  names none), `roles`, `stale_after` (its evidence freshness horizon, `30d`),
  `selector` and `on_conflict` (how rival Claims of a slot settle),
  `captured_required` and `kit` (the installed kit that owns it). It filters on
  `namespace`, `name`, `subject_kind`, `role`, `selector`, `on_conflict`,
  `captured_required` and `kit`; `query Procedure` on `namespace` and `name`.
  `--select` on a definition kind always keeps its name column (`predicate`
  for ClaimType), so a row says which definition it is.
- `query Trigger` lists Triggers by `name`, `schedule` (`cadence`, `cron`,
  `capture_landing`, `window_close`, `generation_accepted`), `target_kind`
  (`line` or `action`), `target` and `lifecycle`; `--select` adds `cron`,
  `cadence`, `capture_contract` and `version`.
- `query Line` lists Lines with their `procedure`, `authority`, `lifecycle`,
  `enabled` (whether the Line's automation is admitting work), its first 25
  live `triggers` and `triggers_total` (a `triggers` filter or a `--contains`
  search reads every live Trigger aimed at the Line, not only the names shown).
- `query SubjectKind` lists `kind`, `rule` (`keys` or `minted`), `keys` (its
  key ClaimTypes in key order), `uniqueness` (`unique` or `hint`),
  `description`, `subjects` (the kind's live Subjects, from the counts Subject
  writes keep), `kit` and `lifecycle`:
  `cruxible query SubjectKind --where 'subjects>0' --order-by -subjects`.
- `query CaptureContract` lists `name`, `version`, `lifecycle`,
  `source_kinds` (`ledger`, `cas` or `external`), `grade`
  (`observed`, `derived` or `predicted`), `admitted_by` (the live ClaimTypes
  whose evidence rules admit it) and `required_by` (those of them that require
  a Capture): `cruxible query CaptureContract --where 'required_by>=1'`.
- `query ProcedureMandate` lists `name`, `procedure`, `grant` (`propose` or
  `settle`), `state` at the evaluation time (`active`, `expired`,
  `not_yet_valid`, `suspended`, `retired`), `scope` (the ClaimTypes a settle
  grant covers), `change_kinds` (the change kinds its scope names, whatever their
  bases), `condition` (its condition QueryDefinition),
  `suspended`, `lifecycle` and `expires_at`:
  `cruxible query ProcedureMandate --where 'expires_at<2027-01-01T00:00:00Z'`.
- `query QueryDefinition` lists `name`, `parameters` (`name: type`, `?` after
  an optional one), `description`, `result_shape` and `lifecycle`; run one
  with `--name`.

`--select` adds `version` to SubjectKind, ProcedureMandate and QueryDefinition
rows (CaptureContract rows show it). The kinds from Trigger on filter on
their columns (not `version`, `triggers_total` or a Trigger's schedule detail;
integers and `expires_at` also compare with `<`, `<=`, `>`, `>=`, and a
many-valued column matches any of its values), list only live rows unless a
`lifecycle` filter is given, and page like any compact query; an answer past 2000 rows is
`capped` and says so. `--order-by` sorts by each column's type (numbers as
numbers, instants as instants), nulls last, ties by name. `--where` filters combine as
all-of; a field is a predicate's full name, its name after the `KIND.` prefix,
`subject_id`, `last_changed`, or `alias.field` after `--follow`. `f!=v` also matches a Subject without the value.
`last_changed` is the generation in which the Subject, or any Claim about it,
last changed (0 for genesis). It compares with `=`, `!=`, `<`, `<=`, `>`, `>=`
and `in`, and selects as a column. As an order key it must come first:
`--order-by -last_changed` lists the most recently changed Subjects first, and
`--where 'last_changed>=835'` keeps only the Subjects changed since generation
835. Either one adds the `last_changed` column. It is read from the
accepted-history index, one lookup per Subject and Claim, never by replaying
history.
`f exists` matches a Subject whose field holds a live Claim, including an explicit
none (a KEV field read in full that shows `none of security.catalog/cisa-kev`);
`f !exists` matches only a field with no Claim at all, one nobody has answered.
To find a field holding a real value, filter on the value
(`listed_in=security.catalog/cisa-kev`); `f=none` refuses.
`--follow field:alias` hops forward along one of KIND's Subject-valued predicates;
`--follow-in field:alias` hops backwards along another kind's predicate whose values
name KIND's Subjects (for example `query project.task --follow-in
project.release.includes:release` lists which releases include each task). Both repeat and
mix, in command-line order. A reverse field is the predicate's full name, or its
name after the pointing kind's prefix;
`orient --kind KIND` lists the predicates that point at KIND as `incoming`. Either
way there is one row per (Subject, followed Subject) pair, and without
`--order-by` rows sort by the queried Subject, then each follow alias.
Names and values are checked first: a wrong kind, field or enum member, or an
operator that does not apply, refuses with its code, the nearest valid names and
a repair. Text output is an aligned table of values and flags (`stale`,
`contested`, `contradicted`, `uncovered`, `unsure_hold`); when the page is
truncated it ends with `truncated: N more rows; next: cruxible query ... --cursor C`
(an answer past the server cap of 5000 rows instead says `truncated: capped at
max_results=5000`). A page holds at most 500 rows (`--limit`, default 50, the same
cap as MCP and HTTP); `--limit` up to 5000, or `--all` (the whole answer, at most
5000 rows), follows the cursor page by page and prints the pages as one table,
the answer read once at the coordinate and evaluation time of its first page.
`--json` gives the full answer with its receipt, and `remaining` counts the rows
past the page. Cells show each slot's answer as `get` shows it; `--status` adds Claims
resolution overturned or reads ineligible, or retired ones, and `--claims` names each
cell's Claims (ID, status, verdict, role) beneath the table. `--spec` runs a
`QueryDefinitionSpec` file inline; `--name` with `--param` runs an accepted
named query (so does a positional NAME given `--param`, `--budgets` or
`--receipt` and no compact option: `cruxible query security.code_facts --param
repo=acme`) (`orient --section queries` lists them, `get query:NAME --detail
proof` reads one), `--budgets` sets its budgets up to the definition's maximum,
and `--receipt full` adds its replay receipt (`receipt.replay`: the Claims each
row read, traversal paths, bound parameters, verdict, and the
`playbill-query-execution-receipt-v1` whose digests replay it).

Author named queries with a `query_definition` input through `cruxible write`
(with `--dry-run` to preview); it lands when policy and the
caller's tier allow. A filter's `now` is the read's evaluation time
(`--evaluation-time`; a Line's run reads at its own evaluation instant) and takes
a fixed offset: `where: incident.opened_at < now - 3d` or `due_at < now + 12h`,
units `d`, `h`, `m`, `s` in UTC (months and years refuse with
`cruxible.query.time_offset_unit_unsupported`; write days). The offset is held in
whole seconds, so `now - 72h` and `now - 3d` are one definition, shown as
`now - 3d`; such a query is a `cruxible-query-definition-v4` (see [Asking
questions](asking-questions.md)). A definition needs only `identity`, `entry` and
`result_binding` (plus the `where`, `projection` and `parameters` it uses);
the rest defaults to one row per Subject (`result_shape: subject`,
`result_cardinality: many`, `dedupe: subject`), supported and current values
with conflicts surfaced, and bounded budgets.
The SDK equivalent is `tx.add_definitions(QueryDefinitionInput(...))` inside
`cx.tx(...)`, followed by the normal approval flow. Omitted ClaimType pins resolve against the intent
base or sibling definitions; explicit pins remain assertions. SDK `vocabulary=`
accepts World ClaimType references and retains their stale-reference checks.
Use `cx.query(name=NAME, receipt="full")` to read the accepted result and receipt.

A QueryDefinition reads a Claim's own role and verdict as well as its value:
`{"kind": "claim_field", "binding": B, "predicate": P, "field": "role"}` (or
`"field": "verdict"`) is a value reference like `claim_value`, usable as a
projection field, in a `where` comparison or membership, and as an ordering key,
and a state tap's rows carry it like any other projected field. `role` is the
statement's role (`derivation`, `environment_binding`, `normative`,
`observation`); `verdict` is the evidence-relative verdict the evaluation
admitted the Claim under, in the `visible_verdicts` vocabulary (`contradicted`,
`stale`, `supported`, `uncovered`, `unresolved`), the same one the row's
`read_claims` record. Both read the Claims the predicate's `claim_value` reads
and nothing else: a conflicted one-cardinality value is a conflicted field, and
a many-valued predicate reads the distinct values of its Claims as a list. An
`eq` comparison on a many-valued literal field holds when any of its values
matches, as compact `--where` does. They
compare and order as `value_type: string`; a literal outside the field's value
set is refused when the definition is declared, and a parameter outside it
refuses the run with `cruxible.query.value_type_mismatch`. At a past coordinate
(`--at`) the verdict is the one that coordinate's accepted evidence gives at the
evaluation time, as every Claim the query reads there is judged. To show which
statuses are an analyst's judgment, project
`{"kind": "claim_field", "binding": "assessment", "predicate":
"security.assessment.status", "field": "role"}`, or filter on it
(`{"kind": "comparison", "left": <that ref>, "operator": "eq", "right":
{"kind": "literal", "value": "normative"}, "value_type": "string"}`).

`authoring_example("query-definition")` builds a named query in the authored
form (`query`, `params`, `from`, `where`, `fields`), with the parameter types
beside it. `authoring_example("query-claims-by-type")` provides a Claim query without
placeholder digests. `authoring_example("query-ontology")` and `authoring_example("query-procedures")`
provide artifact queries; MCP `cruxible_write` accepts
these same typed inputs in `definitions`. Both are `query_definition` inputs.

All Query definitions use `cruxible-query-definition-v3`; artifact queries use
`playbill-query-artifacts-entry-v2`. Select `ClaimType` or `Procedure`:

- `selection: all` selects all live definitions of that kind.
- ClaimTypes support `selection: namespaces` with a sorted, nonempty `namespaces`
  list. Membership is exact: `security.asset.owner` is in `security.asset`,
  while `security.asset.deep.value` is in `security.asset.deep`.
- Procedures support `selection: name_prefixes` with sorted prefixes ending in
  `.`. `security.` selects `security.observe`, but not `security_other.observe`.
  This is an explicit naming convention, not inferred domain membership.

The result shape is `artifact_definition`, cardinality `many`, and dedupe
`artifact`. Results are ordered by identity and include the typed definition,
path, and artifact digest at the requested accepted coordinate. They do not
traverse Claim edges. Only result budgets apply; traversal depth must be zero.
An initially empty result still tracks future membership. Out-of-scope changes
do not alter the semantic result. Truncation remains explicit; the SDK's
`result.artifact_definitions` accessor refuses truncated or refused listings.

Query-backed blocks detect selected definitions being added, retired, removed,
or changed. Their backing proves currency, not that handwritten prose lists
every result. Generate a complete list from an untruncated result and keep that
separate from freeform prose; sync does not render Markdown or HTML.

## pipeline

~~~text
cruxible pipeline plan TARGET [--write-types] [--types-out PATH] [--line-name NAME]
  [--mandate propose|settle|none] [--expires SPAN] [--code PATH]
  [--binding SLOT=PROVIDER#OP]... [--json]
cruxible pipeline test TARGET [--isolated] [--inputs FILE] [--from-run RUN_ID]
  [--evaluation-time ISO8601] [--json]
cruxible pipeline stage TARGET [--expect-new | --expect-existing] [--because TEXT]
  [--line-name NAME] [--mandate propose|settle|none] [--expires SPAN]
  [--expires-at ISO8601] [--valid-from ISO8601] [--renew-mandate]
  [--replace-mandate NAME] [--mandate-name NAME] [--code PATH]
  [--binding SLOT=PROVIDER#OP]... [--dry-run] [--json]
cruxible pipeline replay RUN_ID [--json]
~~~

`TARGET` uses `<module_or_path.py>:<attr>` syntax (for example `release_gate.py:gate`).
`cruxible pipeline plan` inspects resolved bindings, grant previews, and generated row-type
drift without mutating accepted state (and writes row types only with `--write-types`).
`cruxible pipeline test` simulates locally (`--isolated` makes zero daemon or workspace reads;
`--from-run` evaluates candidate code against historical run inputs without settling).
`cruxible pipeline stage` submits a single governed proposal for creation or revision while
keeping review, approval, activation, and Line enablement separate; `--expect-new` and
`--expect-existing` are mutually exclusive and refuse mismatches with zero writes.
`cruxible pipeline replay` re-executes the pinned original Provider code on the daemon against
the recorded run's historical inputs, coordinate, and evaluation time without mutating state.

## procedure

~~~text
cruxible procedure run NAME INPUT_FILE|- [--parameters FILE|-] [--evaluation-time TS]
  [--at FILE|-] [--resolution-contract FILE|-] [--trigger-event FILE|-] [--json]
cruxible procedure measure NAME [--run-id RUN_ID] [--measurement NAME]...
  [--evaluation-time TS] [--at FILE] [--json]
cruxible procedure dispose NAME RESOLUTION_ID --verdict upheld|overturned --reason TEXT [--json]
cruxible procedure readings NAME [--run-id RUN_ID] [--measurement NAME]... [--subject-grain G]
  [--evaluation-time TS] [--at FILE]
  [--limit N] [--cursor C] [--json]
~~~

`cruxible procedure dispose` records a reviewer's judgment and reason on the latest
measurement answer. Find `RESOLUTION_ID` in `procedure measure`, `procedure readings`,
or `get Procedure:NAME`. It requires `GOVERNED_WRITE` and attributes the judgment
to the authenticated principal. Repeating the same verdict, reason and principal
returns the original judgment. Uphold then overturn is allowed; another reason
with the same last verdict refuses. Unknown or replaced answers, closed
(retired/replaced) Procedure contracts, and unavailable books refuse. An overturn
clears the standing answer; measure may produce a replacement while its original
window remains open. Review does not extend an expired window.
`cruxible get Procedure:NAME --detail history` shows a bounded tail of review
judgments alongside revisions, with the total and truncation explicitly reported.
`next` does not choose reviewer verdicts or automatically remeasure.

Read a Procedure with `cruxible get Procedure:NAME`: its card says how it runs
(`runnable`): `direct` (`procedure run`), `line` (only as a Line), or
`unsupported` (no run path admits it), with the nodes behind that answer. The
terminals (`claims`, `inbox`) run only as a Line: a direct invocation carries
no requested authority, no occurrence, and no mandate coordinate, and none is
fabricated for it.

A Procedure names no provider. Each `call` names a slot, and each slot names a
capability (`{"capability": "workspace.file@1"}`, plus an optional
`may_truncate`); acceptance pins the capability by digest. A Line binds every
slot when it is accepted, to the one live operation that serves the slot's
capability and fits it (request, result, effect, and layout coverage of every
Capture field), or to the one its `bindings` name, and rechecks that binding
at each run admission. A direct run fits each slot it is not told about the
same way. No fit refuses `cruxible.line.slot_unfilled` (naming each operation
that declares the capability but does not fit, with its first failing field);
several refuse `cruxible.line.slot_ambiguous` and list the candidates; a named
operation that does not fit refuses `cruxible.line.binding_unfit`, one that
does not serve the capability `cruxible.line.binding_undeclared`, and core's
built-in named for any capability but `workspace.file` and `workspace.files`
`cruxible.line.binding_builtin_mismatch`. Select explicitly with `cruxible
procedure run NAME INPUT --bind slot=provider` (`provider[/build][#operation]`),
or pass `bindings={"slot": "provider"}` to the SDK's `Procedure.run`. A `line`
member carries the same `bindings` mapping alongside its Procedure and
parameters.

An `extract` names the Capture a call returned and a record set of its
CaptureKind's layout (`records`), optionally `header` fields, `duplicates`,
`only_keys` and a key-type override; the layout supplies paths, keys, the row
Contract and field rules. Acceptance pins the record set's row Contract, so a
layout that grows later does not change what an accepted Procedure extracts.

Reading workspace files is core's own capability. A `workspace.file@1` request
is `{logical_source, relative_path}` with an optional `workspace`, the logical
name (last path component) of the authorized root to read under, and an
optional `revision` (`working`); `workspace.files@1` takes `glob` and
`max_files` (default 100, at most 1000) in place of `relative_path` and
returns a sorted list of Captures. Omitted, `workspace` is the instance's
attached workspace, else its only authorized root; several authorized roots
and none attached refuse with path class `workspace_unnamed`, and a name no
root (or more than one) carries refuses `workspace_unknown`, both listing the
names in `workspace_names`. A read outside an authorized workspace root, over
the CaptureContract's selection budget, or with no daemon-local reader refuses
`workspace_file_read_refused` and names its path class. More glob matches than
`max_files` refuse `glob_over_cap` before any file is read. The daemon
resolves the root and records its binding digest on the executed request it
journals (`playbill-workspace-file-executed-source-request-v2`), so a moved
instance still shows a different binding.

A call's request values may reference the run's input, params or an earlier
step's output, but only as a whole value: `{"url": "$params.url"}` resolves,
while a reference inside a longer string (`"https://example.org/$input.id"`)
is passed through literally.

A direct run is identified by its evaluation instant. Without
`--evaluation-time` a direct run evaluates at the instant the daemon admits it
and records that instant as the run's `evaluation_time`; with the same current
Procedure and matching input, an explicit time may reuse a retained
observation under its replayability and age policy.

`get Procedure:NAME` names the unsupported nodes behind its `runnable` answer
before anything runs. Runs append replay-verifiable journal records, and
`cruxible get ProcedureRun:RUN-…` reads a run's state from those records: its
nodes, outcome counts by kind and one line per terminal (`--detail proof` holds
every outcome and terminal detail). `--at FILE` binds the run to an accepted coordinate:
it runs only while the Procedure is still current there.

### Measurements and readings

A Procedure declares measurements -- an accepted query, a Claim statement's
evidence-relative verdict, or the ClaimAttestations on a statement -- and the
generation that accepts the Procedure revision ACTIVATES them: `activated_at`
is that generation's signed acceptance instant, `check_at` and `expires_at`
are that instant plus the declaration's `check_after` and `expires_after`.
Nothing restarts the window per run or per poll.

`measure` evaluates due measurements, and resumes pending ones. It evaluates at an explicit
OBSERVATION instant (`--evaluation-time`, default now) and coordinate (`--at`,
default the current head), which are distinct from the activation coordinate
and from a run's admission coordinate. Before `check_at` a measurement reports
`pending`; at or after `expires_at` with no standing answer it reports
`expired`; neither writes anything. Inside the window `measure` gathers real
evidence -- the exact accepted QueryDefinition run with the declared
parameters and budgets and its receipt retained, the statement's verdict at
that instant with the observation retained as its own journal record (which
accepted coordinate, which Claim artifact, which verdict inputs) and cited as a
`journal_record` proof, or the verified attestations with a declared stance,
one credit per independent principal -- evaluates the frozen resolution law,
and appends one resolution per activation. Attestation evidence is selected at
the observation instant over the complete attestation history, in this order:
only events that had occurred by the observation instant count; the latest of
those per principal is that principal's standing word; validity and stance are
judged on that word alone. A later word does not erase the word that stood
when observed, an expired standing word contributes no proof and does not
revive the word it superseded, and no attestation at all resolves
`indeterminate`, even against a `max_count` of 0, because the law demands
proof for every verdict. The resolution append is a compare-and-set on the
contract partition's head: two evaluations racing to answer first retain one
resolution, and the loser reports the winner's answer. A refused or truncated query
resolves `indeterminate`; it never establishes complete or satisfied evidence.
The latest non-overturned resolution governs: calling again returns the
STANDING answer rather than re-deriving it (the observation instant on a later
call is reported, not re-evaluated), and only an overturned answer reopens the
contract for a fresh evaluation.

With `--run-id`, the standing resolution is bound to the grain that run really
reached as one contract-grade reading: a unit reading needs a succeeded run, a
node reading a node that fired and succeeded, an arm reading a guard that
selected that arm and a target that succeeded. A run that did not reach the
grain reports `grain_not_occurred` and earns nothing; a run that has not
finalized reports `run_not_final`. Readings are keyed on the activation, the
grain, and the run -- or the Line occurrence, so a second attempt of the same
occurrence replays the first attempt's reading -- and a retry with the same
key returns the same record (`replayed`). A retry is any later request by the
same principal: the request attribution a fresh authenticated call re-mints
(timestamp, operation id, request id) is not part of the reading's meaning,
and the retained record keeps its original attribution. The same key with a
different meaning (another resolution, verdict, or value) refuses
`measurement_reading_conflict`. Two requests crediting the same grain at once
land exactly one reading: lookup and append are one compare-and-set on the
reading partition's head, so the loser replays the winner's record. A crash
between the resolution append and the reading append resumes at the reading.
Execution outcome and measurement verdict stay distinct: a completed run does
not satisfy a measurement, and a failed run does not contradict one.

`readings` is read-only: it reports each activation's standing (pending,
expired, or resolved with its resolution id, verdict, value, and retrievable
journal record) and pages through retained readings, at most 200 per page. A
page's `--cursor` continues that page's selection: the observation instant and
coordinate the first page was answered at travel inside the cursor, so a later
page with a fresh clock (every SDK call stamps one) pages the same selection;
changing the run, measurement, or grain filter refuses the cursor. Every
reading a page serves, and every reading a retry replays, is re-read through
its content address, so a warm daemon refuses a missing or corrupt body
exactly as a cold one does. Resolutions and readings are operational exhaust
in the Procedure journal. They are not accepted state and grant no authority.

A complete loop, from a run through a delayed evaluation to inspection and a
retry:

~~~text
$ cruxible procedure run release-guard input.json --evaluation-time 2026-09-06T10:00:00Z
RUN-3f…: succeeded
$ cruxible procedure measure release-guard --run-id RUN-3f…
rollout-healthy: pending reading=no_resolution
  the measurement window has not opened
$ cruxible procedure measure release-guard --run-id RUN-3f… \
    --evaluation-time 2026-09-06T11:00:00Z
rollout-healthy: resolved (satisfied, RSR-9a…) reading=recorded PRD-c1…
$ cruxible procedure measure release-guard --run-id RUN-3f… \
    --evaluation-time 2026-09-06T11:05:00Z
rollout-healthy: resolved (satisfied, RSR-9a…) reading=replayed PRD-c1…
$ cruxible procedure readings release-guard --run-id RUN-3f…
rollout-healthy: resolved readings=1 (satisfied, RSR-9a…)
PRD-c1… rollout-healthy procedure_unit satisfied run=RUN-3f…
~~~

## line

~~~text
cruxible line list [--limit N] [--cursor CURSOR] [--at OID] [--evaluation-time TS]
  [--full-ids] [--json]
cruxible line enable [LINE]... [--runbook RUNBOOK] [--dry-run|--commit] [--at OID] [--yes]
  [--json]
cruxible line disable LINE [--dry-run|--commit] [--at OID] [--yes] [--json]
cruxible line run LINE [--event FILE|-] [--repeat] [--resolution-contract FILE|-]
  [--occurrence-id ID] [--evaluation-time TS] [--parameters FILE|-] [--json [--full]]
cruxible line evaluate LINE [--since TS --until TS] [--dry-run | --dispatch] [--limit N]
  [--cursor CURSOR] [--json]
cruxible line dispatch LINE [--occurrence-id DIGEST] [--retry] [--limit N] [--json]
cruxible line grant LINE --settle-observations [--include-derived] [--create-subjects KIND]...
  [--expires SPAN|TS] [--name NAME] [--dry-run] [--no-accept] [--json]
~~~

Use `cruxible line run LINE --json` for hooks. The summary identifies the
generation the run read by its full Git OID (`coordinate_oid`) and 12-character
prefix (`coordinate`). A settlement records the generation it wrote separately
in `gate_outcome.written_coordinate`. Reserve `--full` for debugging.

`enable`, `disable` and `run` are the normal flow; `evaluate` and `dispatch`
recover what automation missed, and `cruxible next` points to them.
`enable` takes several Lines (`LINE` or `Line:LINE`), and `--runbook RUNBOOK`
adds every Line the Runbook's steps name, after those named, each once; a
missing or retired Runbook, or one whose steps are all actions, refuses before
any Line is enabled. One `LINE` alone prints its enablement as before; several
print one receipt line per Line (enabled, already enabled, or refused with its
code and repair) and a `Lines:` count, `--json` gives `{"lines": [...]}` with
each Line's `enablement` or `refused`, and any refusal exits 1 after every
Line is tried.
`grant --settle-observations` authors one settle Mandate (`scope: observations`)
over every ClaimType the Line's Procedure writes; each must permit only the
observation role, and a Procedure with an `invoke` node refuses. It lowers to the
exact per-ClaimType scope: creates and revises on `extracted` and `measured`
(`--include-derived` adds `derived`), `retire` on `absence` for `mirror` and
`inverse` templates, and `create`/`revise` on `absence` for `inverse`. Subject
creation settles only for the kinds `--create-subjects` names. `--expires`
defaults to `90d` (a span such as `30d`, `12w`, `1y`, `P90D`, or an ISO-8601
instant); `--name` defaults to `LINE-settle`. Text output lists each pinned
ClaimType with its change kinds and bases; the grant lands when policy and your
tier allow, like any change set.
Manual `run --occurrence-id` only asserts the id derived at admission, including
that admission's daemon evaluation instant. A later retry derives a different
manual id. Select retained pending work with `line dispatch --occurrence-id ID`,
using an id shown by `line evaluate` or `get Line:NAME`. The dispatch request,
including any resolution note, can carry up to 512 KiB of JSON.
`run --parameters` overrides the Line's parameters for that one run, checked
against the Procedure's params Contract. A run on other parameters than the
Line's runs without the Line's mandate, so it can propose but never settle.
Triggers always run on the Line's own parameters.
`evaluate --dispatch` does both in one command: it evaluates every page of the
range (following `--cursor` itself, with the same `--until`), then dispatches
each occurrence that evaluation made pending, one by one, and reports both
(`--json`: `evaluations` and `dispatched`). It never dispatches pending work the
evaluation did not produce; `line dispatch` drains that. `cruxible
get Line:NAME` reads a Line: its Triggers, its enablements (state, who enabled
it, the pinned Line version and Trigger versions, how far its daemon has
matched), its pending occurrences and its recent runs.

A Line is authored like any other definition: a `line` input (alone or as a
change-set member) names its Procedure and `parameters` -- the Procedure's
parameter values, over its `parameter_defaults`, which lowering checks against
the Procedure's params Contract, refusing
`cruxible.authoring.line_parameters_refused` with the expected fields. A Line
run's input is empty, so a Procedure a Line runs declares what a Line supplies
as `params` and reads it as `$params.<name>`; `procedure run --parameters`
supplies the same values to a direct run. Its `acquisition` rules, keyed by a
call's Capture field (`listing.capture`), say how old a Capture may be
(`max_age`), which origins a fetch may use, and what a stale, unavailable or
oversized read does. It also names its `bindings` (a slot bound by name to
`provider[/build]#operation`; slots left out are fitted by capability),
`budgets`, `max_authority`, `findings` routed to its inbox
and an optional `trigger_input`. `authoring_example("line")` builds a Line over
the `authoring_example("procedure")` Procedure, with its parameters, an
acquisition rule and `max_authority: propose`.

When a Line runs on its own is not the Line's own: a `trigger` input authors a
Trigger (`triggers/<name>.json`) whose `schedule` is a `cadence`, a `cron`,
`generation_accepted`, `capture_landing` on one exact CaptureContract, or a
`window_close`, and whose
target is one Line (`line_name`) or one registered internal action (`action`,
which takes a `cadence`, `cron`, or `generation_accepted` schedule).
For Capture landings, author by contract name:

```json
{
  "kind": "trigger",
  "name": "on-advisory",
  "line_name": "triage",
  "schedule": {"kind": "capture_landing", "capture_contract": "security.advisory"}
}
```

Add `"logical_sources":["osv.dev.query"]` to the landing schedule, or to the
`capture_event` window below, to route only Captures whose recorded external
source is in that sorted, unique list. Omitted or empty lists match every source
under the contract, including Captures without an external source. `get` and
CLI schedule text show the restriction; `query kind=Trigger` can select
`logical_sources` explicitly.

Prepare resolves the live contract at the pinned base or from the same ChangeSet
(in either declaration order), shows its identity and digest in
`resolved_trigger_contracts`, and stores the existing exact selector and pins.
Contract succession still requires the existing dependency-closure dispositions;
this feature never retargets a Trigger. Authoring takes contract names only:
exact `schedule.event` selectors are refused. For a Capture-anchored window use
`{"kind":"window_close","window":{"kind":"capture_event",
"capture_contract":"security.advisory","duration_seconds":60}}`; fixed windows
remain supported. With `retire: true`, core retains the predecessor's stored
schedule and target without resolving a contract and ignores the supplied
schedule. Missing, retired or wrong-kind contracts refuse with a repair, as does
a resolved digest differing from the Line's Source pin (both digests are shown).
Next: submit the prepared intent, then `cruxible line enable NAME`.

A `cron` schedule is a standard five-field expression (`minute hour
day-of-month month day-of-week`; numbers, `*`, ranges, steps and lists, with
day-of-week 0-7 and Sunday both 0 and 7; no names or `@` macros) evaluated in
UTC, always: a schedule names no timezone, so an instant never depends on a
host's timezone database. Convert local times first (09:00 New York in winter
is 14:00 UTC); a schedule that supplies a `timezone` is refused with that
reason. The Trigger law refuses an expression outside this grammar
(`cruxible.trigger.cron_invalid`). A Line can have several Triggers. **A
Trigger aimed at a Line does nothing until the Line is enabled**: `get` shows
`triggers_inactive: not enabled` on the Line card and on its `orient --section
lines` row until then. Internal-action Triggers need no enablement. Retiring
a Line with live Triggers aimed at it refuses unless they are retired or
retargeted in the same change set. `authoring_example("trigger")` builds
an hourly cron Trigger for the `authoring_example("line")` Line, and `get Trigger:NAME` reads
one. A Trigger never fires retroactively: it matches only Captures recorded
strictly after its version was accepted and fixed windows that close strictly
after it, and admission refuses an earlier one supplied or queued anyway
(`trigger_event_precedes_acceptance`).

`enable` makes the daemon match the Line's Triggers forward from now and admit
what they match, with no explicit call. Enabling needs governed write, even for
an observe-only Line, and keeps only the credential's identifier, never a
token. Runs use the enabling caller's credential, which the daemon rechecks
before every admission: a revoked credential, one moved to another instance, or
one no longer permitted to dispatch stops the enablement with that reason
(`credential_revoked`, `credential_scope_changed`, `permission_insufficient`,
`credential_unbound`); an enablement made with auth off stops
(`authentication_changed`) when the daemon later requires auth. The accepted standing of the principal the enablement
acts as is rechecked too: a credential's bound principal, or on an auth-off
daemon the principal the enabling request claimed, that is no longer active
stops it (`principal_inactive`) and revokes that principal's credentials; an
enablement made with no principal claimed runs as the implicit local operator.
A Line that can propose or settle needs a current ProcedureMandate covering its
Procedure, and refuses to enable while none does. Enablement is per Line, not
per Trigger: it is pinned to the Line version and the exact Trigger versions
aimed at the Line when it was enabled, so any accepted change to the Line stops
it (`line_changed`, or `epoch_changed`), adding, changing or retiring a Trigger
aimed at it stops it (`trigger_changed`), and retiring the Line stops it
(`line_retired`) and closes its pending occurrences, until it is enabled again.
Because a settle mandate, not the caller's tier, authorizes settling, an
enabled Line whose Procedure settles does so on its own under its mandate.

An enablement never catches up. It admits only what it matched itself since it
was enabled or since the daemon last restarted; anything pending before that,
or recorded by `evaluate`, waits for explicit `dispatch`. A cadence or cron
tick is the exception: it is not an event but "the Trigger is due", so when a
Line is enabled or its enablement resumes, a tick still pending from before
closes as `lapsed` -- retained, never run implicitly, and still runnable as
exactly that tick with `dispatch --occurrence-id DIGEST --retry`, even after
newer ticks ran -- and the enablement ticks on at its schedule's next instant
at or after its start rather than catching up on ticks it missed (only
`evaluate` over the missed range recovers them). A cadence's instants sit on a
grid one interval apart from its Trigger version's acceptance, a cron
schedule's on its calendar, and enabling or resuming never moves them: nothing
ticks at the enable or restart instant itself unless the schedule has an
instant there. Each cadence or cron Trigger keeps its own chain, whatever other
Triggers aimed at the Line fired: the enablement matches every instant of its
schedule from where its own matching reached, one at a time, skipping each
tick already delivered (matched, or recorded by `evaluate`). A tick is its
scheduled instant, never when it ran: a tick dispatched late records that
instant as its run's `occurrence_evaluation_time` (the run is still admitted
at the daemon's instant), dispatching recovered ticks late
never skips a live one, and a later tick evaluated first never stands in for
an earlier one still owed. An enablement that fell behind matches the ticks
it owes in order, never passing one undelivered. No tick is due before the
first instant after its Trigger version's acceptance: a new cadence ticks
first one interval after it was accepted, a successor schedule from its own
acceptance.
`disable` stops
further admissions; a run already admitted keeps going, and a retired Line can
be disabled too. Both are idempotent:
enabling a Line already enabled by the same credential at the same versions
returns it unchanged with `outcome: already_enabled`, and disabling a stopped
enablement returns it with `outcome: already_disabled`. Enabling under a
different credential or after the Line changed rebinds it from now (`outcome:
reenabled`). `get Line:NAME` shows each enablement's state, how many pending
occurrences it will admit on its own (`pending_automatic`) and how many await
explicit dispatch (`pending_explicit`), and why it stopped; another
principal's enabling credential is withheld. Idle coverage is checkpointed at
one-minute intervals; event progress and partial scans are retained
immediately. Each enabled Line is drained by at most one worker at a time, so a
slow Procedure never delays matching or another Line. An enabled Line is one
kind of daemon consumer. `cruxible next` reports `consumer_stalled` (with
`detail.kind: line`) for an enablement that stopped by itself (its repair
enables it again) or an enabled Line whose own due work has waited more than 15
minutes (its repair dispatches it, which shows the refusal). A deliberate
disable is not reported.

A restart keeps each enablement and opens a new forward range from the
restart: the downtime is not matched, what the previous range matched but did
not admit stays pending, and timed ticks lapse. For each enabled Line `next`
then shows one `line_coverage_gap` row per range its daemon never matched
(starting at the first tick a cadence or cron Trigger still owed, when its
matching had fallen behind) in which the Line's live Triggers would have fired:
a tick on its schedule, a generation accepted, a Capture landed or a window
closed. A downtime range with nothing due is recorded as evaluated at the
restart and never listed. Each row names the exact
`cruxible line evaluate LINE --since S --until U --dispatch` that covers it and
runs what it finds (the row leaves once an evaluation covers the range). When a
cadence or cron Trigger aimed at the Line had instants in the range, the range
is shown instead as one `trigger_instants_missed` row per such Trigger (see
[runbook](#runbook)), with the same evaluation as its repair. `next` also shows one
`line_work_pending` row while work it matched before the restart, or that was
evaluated explicitly, waits for `line dispatch`. Nothing evaluated or matched
before a restart is dispatched automatically. Rebuilding the disposable event
index similarly opens a new forward range, while retained pending work
survives. Pending work bound to an older Line version is closed as superseded
rather than silently rebound.

Settled items skip review, so a Line whose settle terminal settles items
matching earlier refusals (see [Earlier refusals of the same
statement](#earlier-refusals-of-the-same-statement)) shows as one
`line_settled_prior_refusals` row per live Line: how many settled items matched
and in how many runs, for the Line's current version, with the latest run as a
related identity (`get ProcedureRun:<run>` lists each settled item's receipts).
The row is one keyed read of a count computed in post, never on delivery:
settle delivery does nothing for it. The next consumer counts, each tick, the
settle deliveries the run journal holds past a persisted cursor, in bounded
steps, and `next` runs a bounded catch-up before reading the rows, so the row
is current when looked at. A busy refusal index skips a step and the cursor
makes that lossless; a discarded index resets the cursor and the journal is
counted again. Each settled proposal counts once, and the latest run named is
the latest settlement, whatever order deliveries and recoveries arrive in. Its
repair is the Line successor itself, filled from the live Line: the row's
`repair.arguments.payload` is a `line` authoring input with the same name,
Procedure, acquisition policy, parameters, budgets and trigger input, capped at
`max_authority: propose` so its results are reviewed again, and its command
submits it as is (`cruxible write --because TEXT - <<< '{"definitions":[...]}'`; on MCP,
`cruxible_write(definitions=[...], because=...)`). Read the runs first; to point the
Line at a fixed Procedure instead, submit the same payload with
`procedure_name` naming it. Either starts a new Line version, and the row
closes.

`evaluate` checks a historical `[since, until)` range against every live
Trigger aimed at the Line and records its matches as pending; it never runs
anything. A cadence or cron Trigger matches every instant of its schedule in
the range (on its Trigger version's grid or calendar, none at or before that
version's acceptance) that no match or evaluation already delivered, so
evaluating a `line_coverage_gap` range finds exactly the ticks the downtime
skipped; a `--dry-run` without `--since` reports only the tick due next. A
range that holds no occurrence reports `not_met` with "Nothing was due in this
range; it is recorded as evaluated." and exits 0: the range is covered.
`--dry-run` only reports what the range makes eligible -- `met`,
`not_met`, or `incomplete`, the exact matching events/windows (each naming its
Trigger), and each occurrence's dispatch status (pending, admitted, rejected,
superseded or lapsed) -- enqueues nothing, needs no range, and is a read.
Without `--dry-run`, `--since` and `--until` are required and it needs governed
write. Follow its cursor to finish a bounded page, in the mode that returned
it: a `--dry-run` page's cursor never continues an evaluation that enqueues
(start that one from the range's start), and an enqueueing page refuses a
cursor that would skip a tick no page enqueued, so a range is recorded as
covered only once every tick in it was delivered.
`dispatch` admits pending occurrences using the caller's current permissions
and the ordinary Line admission checks; by default it drains every pending
occurrence (`--limit N` stops after N). `run` and `dispatch` of a Line whose
runs can propose or settle (and `procedure run` of such a Procedure) need
governed write; an observe-only Line or Procedure runs at read-only. A daemon
whose capability ceiling is `read_only` refuses every run and dispatch, because a
run retains its journal and Captures. Permanent
input failures close as `rejected`; changed Line bindings, and occurrences
whose Trigger changed or no longer aims at the Line, close as `superseded`.
Both leave the runnable queue, retaining their evidence and a typed refusal
with repair instructions. Invalid event bindings, unavailable event material,
and Captures that exceed their fixed read budget close as rejected. Budget
refusals name the limiting Line or CaptureContract cap. Accepting a successor
Line can raise its own limit; it cannot override the exact CaptureContract's
cap. Transient authority/provider failures and events whose recorded time has
not arrived remain blocked. Historical evaluation does not reopen closed work.

`dispatch --occurrence-id DIGEST --retry` explicitly retries one occurrence,
binding the current accepted Line version only within the same occurrence epoch
and only while its Trigger still aims at the Line unchanged.
It preserves the exact event/window and rechecks present authority and freshness;
it cannot substitute a newer Capture. An existing admission is always reused.

A Line can bind its trigger Capture to a named Source input
(`trigger_input`); it then declares the exact event it accepts, and every
Trigger aimed at it must fire on that event. Its `max_age` is checked at
admission time, not backdated to when the trigger occurred.

`run` runs the Line once now: one manual occurrence under the Line's own
inputs, budgets, authority ceiling and mandate, recorded on the Line's history.
It never selects, consumes or waits on a Trigger, and runs whether or not the
Line is enabled; a Trigger's ticks and events are unaffected by it. A Line
whose Procedure takes an event (`trigger_input`) gets it through `--event`, a
retained Capture event reference (JSON/YAML, or `-` for stdin); the manual
occurrence's identity names that event. A run on an event the Line's Triggers
already admitted refuses (`occurrence_already_admitted`, naming the run) unless
`--repeat` says to run it again. The occurrence's evaluation instant is the
daemon's; `--evaluation-time` only asserts the instant the caller believes it
is running at, and an assertion outside the daemon's skew bound is refused.
That bound is operational, not wire: the daemon reads
`evaluation_instant_skew_seconds` from `daemon/procedure-runs.json` in its own
state root, defaulting to the 300-second ProcedureMandate skew the bound
protects, and refuses the run if that file exists but cannot be read as one.
A Line whose runs can propose or settle needs a current accepted
ProcedureMandate over its exact Procedure; without one each run refuses
`line_mandate_required`, and `enable` refuses up front with
`cruxible.line.mandate_required`, both pointing to `cruxible write` for a
`procedure_mandate` definition. An observe-only Line -- one whose Procedure's terminals, or
whose `max_authority`, stop at observe -- needs no mandate. A mandate grants authority
only: the Procedure declares `hard_caps`, and the Line owns the operating
budget (`budgets`) within them -- a Line budget that exceeds a cap is refused
(`cruxible.authoring.line_budget_exceeds_caps`) naming each widened cap with
both values, and a Line that states none runs at the caps. A direct run's
ephemeral Line spec carries the caps as its budget. The `authoring_example("procedure")`
template's `hard_caps.wall_clock` is `PT10M`: a wall-clock cap
catches an obviously bad run, not compute management, so the example leaves a
large safety factor rather than a tight one.

A Line whose Procedure ends in a `claims` terminal turns each record of its
`for_each` into Claims about that record's Subject, as the terminal's
templates declare: the Subject's `kind` and `key` (and `create: if_absent` to
create a Subject the key does not name yet), and per template the ClaimType,
its value, role and one-line `rationale` (which may interpolate `{$item...}`
references). Source records carry values only; they never supply Claim IDs,
revisions, retirements or attestations, so a write instruction cannot come
from data. `expect` with `when_absent` on a template is how a run retires or
states a none for an expected Subject the source no longer lists. [Declare
Claims as templates](lines-and-automation.md#declare-claims-as-templates)
covers templates, absence and completeness. Capped at propose, or under a
propose mandate, the run's changes become one proposal, lowered through the
same change-set authoring every surface uses; the exact live
ProcedureMandate is evaluated against the paths lowering changed, and the
proposal is submitted once.

Each written value cites the one root Capture in its own dependency closure,
the Capture its extract read or, when the closure produced none, the Capture
the run was admitted on (a Line's `trigger_input`); none refuses
`proposal_item_evidence_missing`, and a closure with several Captures and no
derivation tying them to one root refuses `proposal_item_evidence_ambiguous`.
A computed value is a Claim under its ClaimType's evidence admission policy,
never an attested observation. The run reports, per terminal, the proposal
id, the exact candidate digest, the operation key, the mandate bound, and the
Claim path each item lowered into; `--json` carries them in
`terminal_egress`. Producing the proposal activates nothing: review it with
`proposal review` and settle it with the proposal verbs.

A Line keeps one open proposal per terminal. A later run whose change equals
that open proposal's -- the same statements (subject, predicate, qualifier,
object, role) on the same evidence content, the same retired Claims and the
same created Subjects; Claim ids, Capture digests and timestamps do not count
-- proposes nothing: the open proposal is kept untouched and the run reports
`line_open_proposal` `still_current` with its id ("no change; open proposal
PROPOSAL_ID still current"). A run whose change differs submits its own
proposal and withdraws the open one as superseded by it, under the run's own
identity: the withdrawal record names the successor (`superseded_by`) and the
run reports `line_open_proposal` `superseded`. Approvals and attestations of the
old proposal do not carry over. The decision is made when the terminal is
prepared and journaled with it, so startup recovery reproduces it; an open
proposal that settled (accepted, refused, withdrawn or rejected) before the new
one landed is left as it is. A proposal that went stale is still open work and
is weighed the same way. Settle terminals are unaffected, including their
fallback proposals.

A value for a many-valued ClaimType is added beside the values already there,
as `write`'s `add` does; a one-valued slot revises its one eligible holder when
the value changes. Each template's rationale is kept with the Claim it
explains: the proposal's own `rationale` names only the run that proposed it
and how many items it carries. `proposal review` shows each item's reason
under its value change (`because:`) and `--detail` pages them
(`--item-reasons-after`); once accepted, `get CLM-... --detail why` carries
the Claim's own `reason`, with the proposal, Procedure, run and terminal that
proposed it, and `--detail evidence` its `rationale`. Both come from the exact
admission that was accepted; when no single admission matches, the revision
carries no attributed `reason`. A proposal reads its items' reasons only
through its own link to the Procedure operation that wrote them, and only an
admission the operation's own terminal submitted is linked; when recovery
delivers to an equivalent admission someone else submitted, the reasons stay
unattached and the run's receipt says `item_reasons_unattributed`. The
reasons are provenance, not evidence: the Claim's Captures are unchanged.

The run's wall-clock budget is enforced inside the terminal, after its items
are prepared and before anything is delivered: a run out of time ends
`wall_clock_exhausted` with the terminal refused for that code and no
proposal. A terminal that delivered is not then reported as out of time.

The proposal ref is keyed on the admitted operation. A retry of the same
operation recovers the same proposal and publishes the same receipt; other
member bytes under the same key refuse `effectful_operation_payload_mismatch`.
A run that dies between preparing its egress and receiving the proposal's
receipt is resolved at daemon startup through the same path and finalized as
`terminal_egress_recovered` with the receipt on its run state. A value whose
closure reached no Capture, or more than one, refuses
`proposal_item_evidence_missing` or `proposal_item_evidence_ambiguous`; a
template the run cannot apply (a missing value, a forbidden role) refuses
`proposal_item_invalid`; a ClaimType that does not admit the Capture refuses
`proposal_lowering_refused` naming the lowering diagnostic; a mandate that does
not cover the request refuses `procedure_mandate_*` naming the failed law.
None of these creates a proposal ref.

A Line whose Procedure ends in a `claims` terminal under a settle Mandate lands the change
without candidate approvals when, and only when, exactly one live settle
ProcedureMandate for that Procedure covers every Claim the change touches: its
namespace and its scope: per ClaimType and change kind (`create`, `revise`,
`retire`), the evidence bases that settle (`extracted`; `measured` and
`derived` only when listed; `absence` for mirror retirements and inverse
writes, the only basis a `retire` may name), an enum or bool ClaimType's
`value: {from, to}`, and its Subject scope. `subjects: expected` is checked
structurally when the grant is accepted: every claims node writing a scoped
ClaimType must fence its Subjects with `within` (absence acts only on `expect`
Subjects inside it), else `cruxible.procedure_mandate.subjects_unfenced`. A
grant is paused only by a governed successor setting `suspended: true`; core
never pauses one. More than one covering mandate
refuses `settle_mandate_ambiguous`. All or nothing: when none covers the change
but a live settle grant for the Line has every changed Claim as a target, any
admissible change outside its scope proposes the whole change under that grant
(inadmissible values are excluded first): `settle_outcome: proposed`,
`fallback_reason` `cruxible.settle.outside_mandate_scope`, and the typed
`outside_scope` listing each gap (`{claim_type, change, basis, term}`, the term
being `claim_type`, `change_kind`, `basis`, `value` or `subject`), on the run
result and on the proposal's settle submission. The grant with the fewest gaps
is bound, then the lowest digest; its condition is not consulted. A change no
grant covers in any other way (namespace, or no live grant) refuses
`settle_mandate_missing`. Settle authority reaches accepted
Claims only, and new Subjects only of the kinds a settle grant's
`subject_creation` names: such a Subject, and the key Claims its creation
writes, settle with the change and are not condition targets. An existing
Subject, or a new one of another kind, is outside every settle grant.
The mandate's optional pinned condition query is then evaluated at the
accepted parent for each changed Claim's target Subject (a grant without one
settles on its scope alone). Besides the target Subject, the condition may
bind the changed Claim's typed new value (`value_parameter`, `$target.value`)
and the value it replaces (`before_parameter`, `$target.before`); each must be
a declared parameter of the type every scoped ClaimType's value binds as. Cruxible
always supplies both when declared, as null when the change has no such value
(a create has no prior value; a retirement or an inverse writes none), so a
parameter default never stands in for target data and a predicate over the
missing value is false. The query must return exactly that Subject,
with every required field present, unconflicted and untruncated. A false or
incomplete condition follows the mandate's declared fallback: `propose`
produces an ordinary proposal, reported with `settle_outcome: proposed` and a
`fallback_reason`, while `refuse` refuses `settle_condition_refused` and
creates no proposal ref. A holding condition publishes the change, reported
with `settle_outcome: settled` and the `accepted_git_oid` it produced. The
accepted record names the mandate digest, and replay re-derives the same
authority from the parent state alone; the change carries no approvals.

A settle terminal whose run's authority reaches propose but not settle -- a
Line whose `max_authority` is `propose`, or a Procedure whose only mandate
grants propose, whatever the caller's tier -- proposes instead: the same
fallback a failing condition takes, reported `settle_outcome: proposed` with
`fallback_reason` `cruxible.settle.authority_capped_by_<term>` and the typed
`capped_by` naming the term that capped it (`line_max_authority`,
`mandate_grant`, `propagated_sensitivity`). It binds the mandate a proposal
would -- a propose grant before a settle grant, and the only mandate at
propose when that is all there is -- and never uses a settle grant's settle
authority, so it settles nothing. A Line graduates from proposing to settling
with a Line successor that raises `max_authority` to `settle`, plus a covering
settle mandate, over the same Procedure: one Procedure serves both stages, so
its digest -- the key its track record is folded under -- does not change at
graduation.

The settle mandate is the authority: any caller permitted to run the Line
triggers the settlement, whatever its own tier, and no caller settles without
one. A caller's tier can raise the run's reported authority above what its
mandate grants, but the terminal still settles only under a covering settle
mandate; when no live mandate grants settle at all, it proposes for
`cruxible.settle.authority_capped_by_mandate_grant`. A mandate that expired or was suspended before publication
refuses `settle_publication_refused`, as does a delegated candidate that no
longer reproduces under its mandate at publication.

Each terminal is reported with the authority it needs (`required_authority`:
`observe`, `propose` or `settle`) and the authority the run held
(`effective_authority`, or `none`). A terminal the run's authority does not
reach is reported `refused_effective_authority` with the `limiting_term` that
capped it -- the Procedure's own terminals, the Line's `max_authority`,
propagated sensitivity, the mandate grant, or calibration -- and the run
refuses `terminal_authority_capped_by_<term>`. The one exception is a settle
terminal capped at propose, which proposes as described above; capped below
propose, it is refused like any other.

A `post_inbox` terminal needs only `observe`: it posts the items the run
selected, as they are, to the Line inbox (`cruxible inbox`), and never changes
accepted state. An `input` that is exactly `{"items": ...}` fans out: the items
field must resolve to a list, and an absent or non-list value refuses
`inbox_item_invalid` without posting. Any other input -- an object, an array,
an empty array, an object that holds an `items` field -- is one item, posted
exactly as it resolved. The daemon attaches to each item only the Captures its
own references select, by exact path: a whole step output, all of its
Captures; a produced `items` list, its elements' own; one element
(`items.<i>`), that element's alone. A reference into part of a value built
from more than one Capture with no lineage for that part -- a sibling field, a
nested list, a list without per-element lineage -- refuses
`inbox_item_evidence_ambiguous` rather than lending the item another part's
evidence. A run posts at most the terminal's
`max_items` (100 when it declares none, at most 1000), counted across its
`post_inbox` terminals; the rest are not posted and the terminal reports
`inbox_truncation` (`cap`, `cap_source`, `selected`, `posted`). One item may be
at most 65,536 canonical JSON bytes and one run may post at most 1,048,576 in
all; a post over either bound refuses `inbox_item_over_budget` and posts
nothing. Rule of thumb: propose when the automation can state the belief, post
when it cannot.

An inbox or claims step whose `for_each` is a Query read's `rows`
(`$steps.<read>.rows`, or the `rows` of a filter or dedupe over them) reads
each row as:

| Reference | Value |
|---|---|
| `$item.<column>` | A column the Query declares (a projection field); an absent value is left out. |
| `$item.subject` | The row's Subject, `<kind>/<id>` (a `subject<kind>` value). |
| `$item.bindings.<name>` | The Subject bound to that Query binding, `<kind>/<id>`; left out when unbound. |

A declared column named `subject` or `bindings` takes its place. Any other
`$item` reference refuses at authoring (`item_reference_unresolved`), listing
what the row offers; declare other values as Query columns.

Known limitation: a settle run submits its delegated proposal against the
accepted head and then activates it. If another generation is accepted between
the two, activation refuses `settle_publication_refused`, and that proposal
stays open but can never be activated, because its candidate no longer
reproduces against the new head. Retrying the same operation recovers the
same proposal and refuses the same way. Withdraw it with `cruxible proposal
withdraw`; the Line's next due occurrence settles against the current head
under a new operation key.

## action

~~~text
cruxible action run NAME [--wait] [--wait-timeout SECONDS] [--json]
~~~

Fire one registered internal action (`floor.refresh`, `evidence.sweep` or
`prediction.anchor_retry`) by hand, outside any
Trigger's schedule. The fire is appended to the same trigger journal a
Trigger's own schedule writes to -- the manual fire's occurrence records
that it was manual and the writer principal -- so the owning consumer's
`due()` picks it up exactly as it would a scheduled fire; NAME need not have
any live Trigger aimed at it at all. An unregistered NAME is refused naming
every registered action. Tier: GOVERNED_WRITE. The result names the fired
event's journal sequence (`event_id`) and `fired_at`.

Without `--wait` this only records the fire; the daemon's normal consumer
runner picks it up and runs it exactly as a scheduled fire, whenever it next
runs. `--wait` (default timeout 60s, up to 300s via `--wait-timeout`) starts
and runs no work itself: it only waits until the owning part's own recorded
progress shows this fire processed, and reports `outcome.status`:
`completed` (the sequence it covers through), `timed_out` (the fire stays
queued and still runs on the daemon's next tick), or `not_supported` (that
part exposes no completion cursor the wait path can observe; the fire is
still recorded and still runs normally).

## runbook

A Runbook is an ordered list of Lines and registered internal actions (D-R36):
no branching and no parameters of its own. Author one with a `runbook` input
(`{kind: runbook, name, steps: [{line: NAME} | {action: NAME}, ...]}`); a
Trigger may aim at it with `runbook_name` on a cadence, cron or
generation_accepted schedule, and each Line step then runs under that Line's
own enablement: a step whose Line is not enabled stops the scheduled run there.
A scheduled Trigger fires only while the daemon is running. An instant missed
while it was down is not run afterwards. Only time schedules (cadence and cron)
can miss instants; other Triggers fire on daemon events. The first evaluation
after a restart records, for each authored timer Trigger, the instants that fell
due while no daemon ran, and `next` shows one `trigger_instants_missed` row per
Trigger (`detail`: `since` and `until`, the first and last missed instant,
`count`, and `target`), whatever it targets. Its repair runs the target:
`cruxible runbook run NAME` for a Runbook, `cruxible action run NAME` for an
internal action, and for a Line the `line evaluate` of the range its restart
left uncovered. A Runbook or action row stands until the target runs after the
restart (by hand or on its next instant), and another outage before then adds to
it (the earliest `since`, the latest `until`, the summed `count`); a Line row
stands until an evaluation covers the range. The Triggers creation seeds (the daemon's own housekeeping) are not
reported, and nothing is ever caught up automatically. A Runbook's scheduled runs never overlap:
instants that come due while its run is still going are folded into one run
right after it, and nothing reports the folded instants.

`cruxible runbook run NAME` runs the steps in order, each Line as your manual
`line run` and each action fired as `action run` fires it. It stops at the
first step that fails or sends writes to review (a proposal, or the Line's
open proposal kept current); later steps report `not_run`. Exits 1 when a
step failed; a stop for review exits 0. `--dry-run` prints the preview
instead.

`succeeded` says a step's Line run finished, not what it achieved. Each Line
step (and each `line run`) carries `counts`:

| Field | What it counts |
|---|---|
| `written` | new, revising and inverse Claims (`settled` + `proposed`) |
| `unchanged`, `retired` | restatements; retirements |
| `refused` | items not written, with `top_refusals` (code and count) |
| `inbox` | items the run posted to its Line's inbox; null when unreadable and the journal proves none (counts as needing attention) |
| `inbox_new`, `inbox_seen_again` | `inbox` split into postings that made a new item and re-sightings of an item already there; null when the split is unknown (an unreadable inbox, or a run recorded before the split) |
| `inbox_unposted` | items an inbox cap left out of the run's posts |
| `complete` | false with `incomplete_reasons` (node and kind) |

`attention_steps` names the steps that were incomplete, refused an item,
posted a new inbox item, left items out under an inbox cap (nothing posted
them, so some may be new), or posted to the inbox without a known split. A
step whose posts were all re-sightings is not among them. The CLI prints the
list after `completed`, marks each such step with `!`, and shows the inbox as
`inbox 0 new, 100 seen again` (with `, N over the cap` when a cap cut items).

`cruxible runbook preview NAME` shows what each step can read (Queries, and
the ClaimTypes, kinds and keys behind them, late reads marked), write and
create, which provider slots it calls and their bindings, what its Mandate
settles and what would go to a proposal (and stop the run), and which
capture_landing and generation_accepted Triggers its writes can set off, in
or outside the Runbook. Order problems name a read of what only a later step
writes, or of what no Line writes. It is composed from accepted definitions
only: nothing runs and no outcome is predicted. A call prints its slot, the
bound build as `Provider:NAME/<12 hex>` and the operation, and the capability
the slot names:

~~~text
      calls  SLOT -> Provider:NAME/<12 hex> OPERATION  (capability NAME@N)
~~~

Each step also lists what its run needs from outside accepted state, one
`needs` line per input: a workspace `file`, the `files` a glob matches, a
`fetch`, or a `capture` its Trigger hands over. Each names where it reads (the
path, glob or URL, resolved from the Line's parameters), the CaptureContract's
format and limits, and the Line parameter it comes from. The parameter's
description, when the params Contract gives one, follows on its own line as
written. A workspace file also says whether it is there now, checked with the
daemon's own workspace reader: `present`, `absent`, `refused` with the reason
a run would refuse it (a symbolic link, a path outside the workspace, a file
over the byte limit or one it may not read), or `no_workspace` when no
workspace is attached. That check stats each path component and opens the
file to confirm read access, reading no byte of it. A fetch lists
the origins the Line permits. `--json` (and the MCP `cruxible_runbook_preview`
tool) carries the same list as each step's `inputs`.

~~~text
   1  Line:security.sbom-import.app  Procedure:security.sbom-import
      needs  file sbom.cdx.json (json, at most 1 MiB, parameter relative_path): absent
        The CycloneDX JSON SBOM of the application, exported by your build.
~~~

A run that cannot find the file refuses `workspace_file_read_refused` with the
path in its message, and its details name the `relative_path`, the
`parameter` and its `description`. Its repair says where to place the file.

## inbox

~~~text
cruxible inbox list [--line LINE] [--status unread|acknowledged|dismissed|linked]
  [--limit 50] [--cursor CURSOR] [--json]
cruxible inbox get ITEM [--json]
cruxible inbox ack ITEM [--json]
cruxible inbox dismiss ITEM --reason TEXT [--json]
cruxible inbox link ITEM (--proposal ID | --subject KIND/ID) [--json]
~~~

The Line inbox holds what Lines sent to intelligence: the items a `post_inbox`
terminal selected and could not decide. `inbox list` (and MCP and the SDK) shows
one compact row per item: id, status, Line, kind (the posting terminal), seen
count and a one-line title read from the payload; `inbox get` shows every field
and the whole payload. It is operational state (a journal and
a rebuildable index under the instance's exhaust), never accepted state.

Each item is its payload exactly as posted -- untyped instance data -- inside a
core envelope: `line`, `procedure`, `node_id`, its `dedupe_key` (payload
digest, Line and posting node), `occurrences`, its `first_sighting` and up to 5
`recent_sightings` (newest first; each the run, its time and the
`source_capture_digests` that item's dependency closure reached), `status` and
your latest `disposition`. Evidence is not part of the key: a Line that re-reads
its source each tick and finds the same rows posts one item per row, seen once
per tick, each sighting keeping its own Captures. Two `post_inbox` terminals of
one Procedure are two authored reasons to post, so the same payload under each
is a separate item. `ITEM` is the `INB-` id or a unique prefix of it with at
least 12 hex digits.

`list` returns the newest postings first with a bounded payload preview, made
when the item was posted (a long payload is a `TruncatedText` of its canonical
JSON), so a page never reads whole payloads; `get` returns the whole payload
and the item's 10 most recent dispositions, newest first, with
`disposition_count` counting them all (the inbox journal keeps every one).
Dispositions are yours, never automatic: `ack` (seen, owed nothing), `dismiss --reason` (recorded verbatim), or `link` to the
proposal you wrote or to an accepted Subject such as a note. Repeating the
item's current decision records nothing. Posting the same dedupe key again
creates no new item: it counts the sighting (`occurrences`, and
`recurred_since_disposition` once decided), and the item keeps its status and
decision. The same key is the same payload, so a re-sighting is not new work;
a changed payload is a new key and a new `unread` item.
Reading needs read permission; dispositions need governed write.

`cruxible next` reports one `line_inbox_unread` row per Line with unread items,
with the count (the Line's volume) and the `cruxible inbox list --line LINE
--status unread` that shows them; the row clears once each item is judged.

`cruxible next` reports a `line_input_missing` row for each workspace file that
an enabled Line, or a Line that a live Runbook runs, reads and that is not in
the workspace. The row names the path, the parameter and its description, and
its repair says where to place the file. It is `setup` while the Line has never
run, and `repair` once a run read the file and it was then removed. The files
come from an index kept as Line and Runbook definitions are accepted, and each
is checked with one stat: `next` never scans the workspace.

## prediction

~~~text
cruxible prediction propose REQUEST_FILE [--json]
cruxible prediction settle PREDICTION_ID --observation CLAIM_ID [--json]
cruxible prediction settle PREDICTION_ID --request REQUEST_FILE [--json]
cruxible prediction list CLAIM [--json]
~~~

A prediction is stored as a resolution contract: `get ResolutionContract:NAME`
reads one, with its bound windows and their state.

Every Claim version these commands need is named by Claim ID (`CLM-...` or
`Claim:CLM-...`); the daemon resolves its artifact and statement digests and the
coordinate that accepted it. The exact `ClaimVersionReference` object is still
accepted, as the advanced form, anywhere a Claim ID is.

`prediction propose` submits a governed ResolutionContract whose `hypothesis` is
an already accepted Claim (by ID) and returns the proposal ID and authoring
intent. The contract pins the exact version the ID resolved to, and must be
accepted before it can bind an investigation or settlement. `prediction list
CLAIM` returns the accepted contracts testing that exact Claim version (retired
ones included) and says so when there are none; contracts testing an earlier
version of the Claim are not listed, and pending predictions and settlement
outcomes are read with `get` and `next`.

`prediction settle` names the prediction by its contract name, or one of its bound windows
by its bound contract ID (`RSC-...`), and the settling observation by Claim ID.
The daemon resolves the exact live contract reference and, for a bound window,
its anchor event; a window the worker does not hold, or whose contract version
is no longer live at the accepted head, is refused with
`prediction_window_unknown`. It checks the observation against the contract's
selector, mechanical rule, and bound window. `--request` takes the advanced
request: an exact contract reference, an explicit anchor event, or terminal
evidence. Terminal-backed settlement additionally requires one delivered
`claims` receipt from the same investigation whose outcome is
`settled`; one that fell back to a proposal does not qualify. It records
the activation and resolution in operational exhaust; it does not create or
mutate Claims. A failed attempt or an unevaluable
observation does not settle the hypothesis as false. A direct `procedure run`
never runs effectful terminals; they run only on a Line. The `prediction_settleable` row
in `cruxible next` renders `cruxible prediction settle RSC-...`; add
`--observation CLAIM_ID`.

The observation's time is when its Claim version was accepted. When that falls
outside the window, settle reads the latest re-observation recorded while this
same version was live whose Capture was observed by the window's close; re-observations
observed after the close are skipped, not read. If that Capture was observed
after the contract was accepted and inside the window, the observation counts
at its observed time. The resolution then cites the
re-observing Capture (`capture`) and its re-observation record
(`journal_record`) next to the Claim statement, and its authorization source is
`reobservation_admission`. An unchanged value stated before the prediction was
accepted therefore settles once a later run re-observes it.

An observation outside the window is refused with the bound it misses, and the
refusal's context carries both times:

| Code | When | Context |
| --- | --- | --- |
| `prediction_observation_predates_contract` | observed at or before the prediction was accepted; an unchanged value needs a re-observation recorded after that | `observed_at`, `contract_accepted_at` |
| `prediction_window_not_open` | observed before the window opens | `observed_at`, `window_opens_at` |
| `prediction_deadline_passed` | observed after the window closed | `observed_at`, `window_closed_at` |

A window that closed with no observation inside it cannot settle:
`prediction settle` refuses with one of these codes, and the
`prediction_settleable` row stays until the contract is retired. Cruxible does
not assign a meaning to a window that closed unobserved (a lapse, or a
resolution where the contract declares absence decisive); retire the contract
to clear the row.

## block

~~~text
cruxible block repin FILE BLOCK_ID [--claim ID]... [--query ID]...
  [--backing SHA256] [--params CANONICAL_JSON]... [--workspace-root DIR]
  [--evaluation-time TS] [--artifact ID]... [--currency-policy warn|require_current]
  [--clear-claims] [--clear-queries] [--clear-artifacts] [--render] [--dry-run]
cruxible block sync [PATH]... [--all] [--workspace-root DIR] [--check] [--json]
cruxible block detach PATH... [--workspace-root DIR] [--dry-run|--commit] [--at DIGEST] [--json]
cruxible block depublish FILE_ID BLOCK_ID [--dry-run|--commit] [--at OID] [--json]
~~~

Blocks are stamped, and nothing regenerates them on its own. The workflow: write
the markers and the prose (or `repin --render` for a rendered table or list),
`repin` to stamp, let `next` or `block sync` report a block stale or dirty,
re-check it and repin; `block depublish` and then `block detach` when the
block is no longer wanted. A rendered block is the exception: it is derived from state, so
`block sync` re-renders a stale one itself, and a plain `repin` renders it again
(below). The client, not the daemon, computes every stamp: `repin` reads the
backings, writes the marker and then declares the block to the instance. FILE
is the page's workspace path or its catalog name.
`--render` writes the body from the block's one `--query` backing: a Markdown
table of the result Subjects and their projected fields, or a bulleted list of
Subjects when the query projects none, and `_No rows._` when it returns none.

### Two kinds of governed passage

A page can supply **evidence**: its captured bytes can back a cited passage.
A projection page need never supply evidence. What a page holds is one of
exactly two kinds of governed block, and they never overlap.

A **source block** is ordinary prose the author wrote, made governed by a Claim
that cites its span. There is no marker: write the passage, capture the page
through `cruxible files compile` / `propose`, and author the Claim citing the
span it states -- `copied_from` when the passage states the value verbatim,
`supported_by` when it rests on the passage as evidence. This is the kind for
"the page says this, and here is the Claim that stands behind it".

A **projection block** is a passage HELD TO an explicit list of accepted
Claims, artifacts and queries, marked in the file by a marker pair and declared
with `block repin`. The body is git-tracked text: prose an author writes, or a
table or list `repin --render` writes from the block's one named query. What the
marker commits to is which accepted state the passage is accountable for, and
`cruxible next` and `block sync` prove that state has not moved under it. This
is the kind for "this table reflects these Claims". Authored and rendered
blocks are governed the same way; nothing rewrites either on its own.

Evidence never comes from a projection window. A citation of any role and any
origin whose span lies inside a stamped block refuses --
`cruxible.projection.evidence_from_projection`, at the daemon, not only in the
SDK -- because a block that was both kinds would let a page attest itself into
concrete. Prose outside every window is the author's own and stays citable.

### Declaring a projection block

`block repin --claim ID --claim ID ...` is how a projection block is created.
Each ID can be a full Claim ID or a unique handle such as `CLM-123456abcdef`.
The stamp records the full ID at the selected coordinate.
Write the marker pair by hand around the prose you want governed (see
[Projection block markers](#projection-block-markers)), then repin it naming
every backing: the client re-reads and re-proves each Claim at the
accepted coordinate, computes the stamp, writes the marker, and registers the
block with the instance. Up to 512 backings fit in one block
(`MAX_PROJECTION_BACKINGS_PER_BLOCK`, inside a 128 KiB stamp), and a block that
would need more refuses rather than truncating. **`repin` mints no Claim.** It
declares that this passage reflects Claims that already exist, which is exactly
what a projection block is.

A block binds explicit Claims, Subject/ClaimType artifacts, and optionally one
query. All are dependencies: Claim statement changes, retirement or overturn;
artifact digest changes; and query definition or semantic result changes require
review. A query keeps selecting current membership, including additions and
removals. It is not converted to a static Claim list. Missing, refused, or
truncated query results are reported as unchecked, never current.

`--currency-policy warn` (the default) makes drift advisory. `require_current`
makes drift or an incomplete dependency check fail workspace checks and produces
a blocking `cruxible next` finding. Invalid markers and integrity failures always
fail. A zero exit means the configured policy passed, not that every block is
current: advisory stale, dirty, retired-backing, and unchecked findings remain
in the result for the author to review. Repin follows that review, whether the
prose was revised or reaffirmed. This policy never blocks acceptance of underlying
state. Cruxible does not serve Markdown or HTML, and reading or exporting a local
package is not a freshness check.

Repin preserves omitted categories and policy. Supplying `--claim`, `--query`, or
`--artifact` replaces only that category; `--clear-claims`, `--clear-queries`, and
`--clear-artifacts` remove it explicitly. At least one dependency must remain.
SDK callers use `None` for omission and an empty sequence for removal. Repin is
the author's declaration after reviewing the prose, not proof that arbitrary
prose follows logically from its backings. Ordinary repin preserves the body;
the SDK can install explicitly supplied reviewed body bytes.

A rendered block is not prose. When a block's body is still exactly its one
query's rendering at the stamp's own coordinate and time (the test sync uses,
below), a repin with no body and no `--render` renders it again from that query
(or the new single query it names), keeping its other backings, so the repair
`next` and `block sync --check` name for a stale rendered block runs as written.
A repin that cannot render such a block (a `--backing` successor, or Claims or
artifacts added) refuses and writes nothing; so does one whose proof cannot be
taken because the query does not answer at the stamp. The refusal names the
ways on: keep one query backing, retry once the query answers, repin with
`--render`, or edit the body first, which makes it prose kept as written.

No authoring option publishes a Claim as its own page text: a block whose one
backing was the Claim it states would be a source block projected as its own
projection, the overlap the two kinds never allow.

Projection block operations (`block repin`, `block sync`, `block detach`,
`block depublish`) run through the CLI and Python SDK.
MCP `next` renders CLI fallback commands for block repairs.
Detaching is `block detach`: its preview
reports what the edit would change and is pinned to the pages' bytes, and a
commit with `at` refuses if a page changed since. When no block can be detached
(every row refused, for example `block_still_published`), the status is
`unchanged` and the rows say why; the CLI offers no commit then. `--dry-run`
on a repin computes and checks the stamp and writes nothing: no manifest, no
page edit, no declaration.

### Projection block markers

A projection block is the byte range between one opening and one closing
marker, each on its own line:

~~~text
<!-- cruxible:block:BLOCK_ID -->
...the governed prose...
<!-- /cruxible:block:BLOCK_ID -->
~~~

- `BLOCK_ID` matches `[a-z][a-z0-9_.-]{0,63}` and is unique within its page.
- The opening above is the **bootstrap** form you write by hand. `repin`
  replaces it with a stamped opening, by default the compact form
  `<!-- cruxible:block:BLOCK_ID:ref:HEX12 -->`, where `HEX12` is the first 12 hex
  of the stamp's digest and the stamp itself is kept in
  `.cruxible/manifests/`; a block repinned without compaction carries the stamp
  inline as `<!-- cruxible:block:BLOCK_ID:STAMP -->` (unpadded base64url of the
  canonical stamp JSON). Never edit a stamped opening by hand; repin it.
- Each marker starts at column 0 and ends with a line feed (LF, not CRLF), and
  the body ends with a line feed.
- Markers inside a fenced code block (``` or ~~~) are text, not markers.
- Blocks never nest or overlap, and every opening has its closing marker.
- The page must be a file entry in `.cruxible/files.yaml` (or `files.yaml`);
  that catalog names the block's `source_id`, which a bootstrap marker cannot.

### Checking and detaching

`block sync` and `cruxible next` use the same currency evaluator. A sync checks
all blocks at one accepted revision and evaluation time, sharing query facts and
lineage reads. Claim-backed checks currently build accepted query facts once
per invocation; each distinct query is evaluated once. Artifact-definition
queries use their indexed reader without building Claim facts. Lineage reads
still consult accepted history, with batched and cached source reads. The batch
request currently supports at most 4096 stamps, without client chunking.
It reports `unchanged`, `stale`, `dirty`, or an incomplete/refused
check with diagnostic details. A dirty body does not suppress dependency checks,
and one failed dependency does not hide the others. Repin acknowledges a reviewed
body and refreshes its dependencies; there is no separate accept-local bypass.

Without `--check`, `block sync` converges what is mechanical. A stale block
whose body is its query's rendering -- one query backing (other Claim or
artifact backings beside it are kept), an unedited body, and
that query evaluated again at the stamp's own coordinate and evaluation time
renders exactly the stamped body -- is derived from state: sync re-renders it
from the query at the head, writes the page (whole-file compare-and-swap) and
repins it, reporting `rendered`. A block whose query does not answer at the
stamp cannot be proven rendered; sync leaves it stale and unwritten. Stale prose is only reported: repinning it is
the author declaring the text right. Sync then records the declared blocks of
the pages it checked for block-churn detection (as every `block repin` does for
its page), which needs governed write. `--check` is the pure report: it
re-renders nothing, records nothing and writes nothing. Advisory findings
remain visible without a nonzero exit; `require_current` findings and integrity errors fail the check. An unreadable or ambiguous lineage remains an incomplete check, with
exact successor candidates where available. `repin --backing DIGEST` selects a
live successor explicitly.

`block detach PATH...` removes markers from a depublished block or a declaration
belonging to a different instance, preserving its prose and all bytes outside
the block. A block still published is refused (`block_still_published`, with
`cruxible block depublish FILE BLOCK` as its repair). It uses a whole-file compare-and-swap and
does not rewrite or approve prose. `--dry-run` reports what would change and is
pinned to the pages' bytes; `--commit --at DIGEST` refuses if a page changed
since that preview.

### Depublishing

`FILE_ID` is the stored projection file identity; the file and catalog entry need not still exist.

`block depublish FILE_ID BLOCK_ID` releases the registration that demands a
block's frame. Every block `block repin` declared is registered with the
instance, and `cruxible next` reports a registered block whose marker is no
longer in the file as blocking, correctly, until the block is meant to be
gone. Depublishing is what
says so, and the blocking row names this verb.

The registration is protocol state and says nothing about what a block CONTAINS:
it records that this instance stands behind this marker. It is also the identity
`workspace detach` refuses on, so a worktree cannot move out from under markers
a host still owns.

It edits no page and retires no Claim. Retire the backing Claim with an
ordinary retirement if the statement is also being withdrawn, depublish when
the block itself is not coming back, and strip the markers (`block detach`, or
by hand).

**Depublishing is one of two steps: the marker still has to leave the page.**
The verb touches the registration and nothing in the workspace. There is no
`--strip` -- removing bytes from a file is the operator's explicit act, not a
side effect of a ledger release -- so between the two steps `cruxible next`
reports the marker as `unregistered_projection_block` with the repair
`remove_or_register_projection_block`. That is a warning rather than a blocking
row, and it is the opposite instruction to the row it replaces, which asked for
the frame to be restored. Remove the marker pair with `block detach PATH`
or by hand and it clears.

## next

~~~text
cruxible next [REF] [--evaluation-time TS] [--access-profile FILE|-]
  [--expiring-within P7D] [--workspace-root DIR] [--delta DIGEST]
  [--limit N] [--cursor CURSOR] [--include-claimed] [--skip-workspace-scan]
  [--brief | --json]
~~~

Returns the deterministic repair queue at one accepted coordinate. Pass an
optional positional `REF` — one Subject (`kind/id`, `Subject:kind/id`, alias,
or keyed ref) or one Claim (`CLM-...`, `Claim:CLM-...`, or `kind/id#field`,
live or retired) — to narrow the queue to that target and scan only the
workspace files it needs: the files cited by its live Claims plus every file
holding registered projection blocks. Membership is decided on the full
grouped queue by one rule: a row belongs if its `subject_identity` or
`related_identities` (or any grouped finding's `subject_identity` or
`related_identities`) names the Claim, the Subject, or a live or retired Claim
of that Subject, or if it is a `subject_kind_undeclared` row whose `kind`
equals the target Subject's kind; grouped rows stay intact when any member
matches. In 0.8.4, a narrowed `cruxible next REF` does not list open proposals
that would change the target, and an unregistered projection block in an
unrelated file appears only in the full queue — run `cruxible next` without
`REF` to see them. Any relevant source that was not scanned is reported as
unobserved (`citation_source_unobserved` or `unobserved_sources_omitted`),
never silently clean. A wrong, ambiguous, or non-Subject/non-Claim ref refuses
with a named repair. The client
stamps the current UTC evaluation time when `--evaluation-time` is omitted,
parses `--expiring-within` ISO-8601 durations client-side without changing the
integer-microsecond daemon wire, and observes its configured floor locally. If `.cruxible/files.yaml` or root-level `files.yaml` exists, the client also
observes readable source-file digests, including paths explicitly authorized by
a local overlay. For cited files whose local SHA-256 matches the unique recorded hash of every
live citation to that source, the rule is that the file has not drifted: the
client sends an explicit unchanged observation (which the daemon verifies
against its recorded hash) instead of uploading file bytes to coverage
resolution; changed or multi-version files still upload their bytes for
resolution, and skipping unchanged files never reduces checking of changed
files. Skipping unchanged files may also free scan budget so changed files are
checked more fully than in a full scan (never less). Because unchanged files
are not sent through the occurrence scanner, two
differences from a full-byte scan are accepted by design: an ambiguous citation
(cited text appearing more than once) inside an unchanged file and scan-budget
exhaustion notes for unchanged files are not emitted. Unreadable or unresolved sources are omitted individually; the
daemon looks for each citation's quoted bytes in the observed sources and names
drifted or unobserved citations: a citation stays current while its quoted bytes
occur unchanged, however much of the file it spans. The daemon reads no clock or
workspace.
Without actual source or drift observations, `workspace_sources` remains explicitly
unobserved. Procedure-catalog coverage is accounted for separately as
`workspace_projections` and cannot imply that workspace sources were scanned.
An entry with `kind: procedure`, a `Procedure` identity, and a workspace-relative
`locator` declares projection intent for that accepted Procedure. Where the
workspace turns on the Procedure projection advisory (off by default), a
complete, coordinate-bound catalog observation reports every live Procedure
without such an entry in the `procedure_catalog` status facet; the repair
carries their exact hand-edit entry shapes.

The result's `status` reports the environment the queue was read in, beside the
work rather than as rows: `instance` (active or decommissioned; decommissioned
sets `blocking`), `floor`, `ledger_mirror`, `provider_lane`,
`procedure_catalog`, `compiler`, `line_dispatch`, `consumers` (the daemon's
workers and enabled Lines) and `triggers` (whether a live Trigger schedules
every internal action). Each facet carries a
`state`, and a `repair` while it needs attention. The CLI prints facets that
need attention before the rows.

`compiler` compares the accepted head's compiler with the one the daemon runs.
`upgrade_available` means an explicit forward edge exists, and its repair is
the bare `cruxible compiler upgrade`, which targets the compiler the daemon
runs (the facet's `running_compiler_digest`); see [compiler](#compiler) for
when that one command also signs and activates it.
`no_upgrade_path` means the accepted compiler has no edge to the running one,
for example a daemon older than the state it serves; nothing is proposed.

`line_dispatch` counts the Line occurrences that `line evaluate` or a listening
daemon queued for dispatch and nothing has admitted yet, per Line. It is
`waiting` while every queued occurrence's window is still open and `due` once
one could be admitted at the evaluation time; the repair is
`cruxible line dispatch LINE_DIGEST [--limit N]` for the Line with the
oldest due occurrence. Nothing dispatches implicitly. A caller whose access
profile excludes instance material reads `not_observed`.

These rows come from the daemon's consumers rather than from a computation at
read time. Findings are what a worker last observed, so each row reflects its
last check:
- `evidence_unavailable` names a Capture the next worker found missing or
  corrupt, with the live Claims that cite it. The sweep records the damage in
  the body store's landing log, so from then on their verdicts read its
  evidence as not replayable, a corrupt body exactly as a deleted one, and
  `next` and `orient` still answer; only a read of the bytes themselves
  refuses. Restore its bytes, or recapture and re-cite; the worker's next check
  records the repair and clears the row.
- `claim_evidence_erased` names a live Claim whose every cited Capture, its own
  words aside, has had its retained body erased (`capture erase`), with those
  Captures. The row adds no verdict of its own (a field that requires current
  evidence already reads the Claim `stale`). The repair is `cruxible rebind
  CLAIM --citation HEX --capture CAP-...` with a fresh observation under the same
  contract; once no erased Capture is cited the worker clears the row. The
  Claim can also be revised onto new evidence or retired, which clears the
  row too.
- `prediction_settleable` names a ResolutionContract with a closed bound window
  whose resolution journal holds no current answer, with its hypothesis Claim.
  `detail` carries the window, its `anchor_event` (null for a fixed window), the
  `bound_contract_id`. An event window has one row per
  anchor. The repair is `cruxible prediction settle RSC-...`; add
  `--observation CLAIM_ID` naming an accepted observation inside the window. The worker does not check that such an observation exists; if
  none does, see the note under `cruxible prediction settle`.
  The worker clears the row when the settlement lands, and restores it if that
  answer is overturned.
- `prediction_window_unbindable` names a ResolutionContract with a matching
  anchor Capture whose retained material no longer binds a window, with the
  refusal `code`. Restore the material, and the worker binds the window on its
  next `prediction.anchor_retry` event (or at once, when a landing stores the
  missing payload body); or retire the contract.
- `consumer_stalled` names a consumer that stopped by itself or stopped
  keeping up, with its kind in `detail.kind` and the kind's own repair.

Because those rows are what a worker last observed, `status.consumers` says how
current that observation is: `current`, `lagging` (a worker is behind on
generations or has not finished earlier sweep/retry work before another fire;
this facet asks for
attention), `stalled` (already a `consumer_stalled` row), or `not_running` when
no consumer loop is running, as while a daemon shuts down. There, worker rows stand as
of each worker's last pass. `detail.workers` lists each built-in worker's state
and cursor, including disabled ones, and `detail.line_enablements` counts the
instance's enabled Lines as `running`, `stalled` or `stopped` (the text header
prints `Status: line enablements ...` when any is stalled or stopped). The `next` entry
keeps each part's figures under `queue`, `evidence` and `prediction`. Evidence
rows carry when they were observed in their own detail; prediction rows omit
observation timestamps so their identity stays stable while the finding is
unchanged.

A current `unsure` examined attestation holds a row, and `status.held` counts
the rows held. A hold lasts only while its basis is unchanged:

| Row | Held while |
|---|---|
| `claim_conflicted` | every contender carries a hold made by someone whose accepted coordinate already had every contender's current version |
| `claim_contradicting_evidence_available`, `claim_new_evidence_unreviewed` | the hold was attested after that evidence |
| `claim_dependency_stale` | the hold's coordinate already had each upstream Claim's current version |
| `claim_stale_evidence`, `claim_uncovered` | the hold was attested after the last expiry, until its `valid_until`, else the ClaimType's `unsure_hold_for`, else 30 days |

A revised Claim, a later support or contradict from the same principal, or a
lapsed validity window ends the hold, and the row returns.

Every caller sees every row. Each repair needs the permission tier of the tool
that performs it (approval needs graph write; settle, line enable, line evaluate and
authoring need governed write; a Line dispatch needs what the Line's runs need). When the
caller cannot perform a row's repair, or a nested finding's, the row stays: its
`repair` is withheld (`null`) and `repair_requires` names the `tool`, the `tier`
it runs at, and `because` (`tier`, or `allowlist` when an MCP session's
`CRUXIBLE_MCP_TOOLS` allowlist excludes that tool, or `authoring` when the
caller cannot author on the instance at all, with `authoring_refusal` carrying
the code, detail and repair `whoami` reports). The text output prints
`repair withheld: cruxible <verb> needs the <tier> tier` (the MCP tool name
when no CLI verb maps), led by the identity repair
when authoring gates it. Nothing is left out. A status facet (the compiler, floor, ledger mirror and
so on) always reports its state; when its repair is one the caller cannot
perform, the repair is dropped and the facet carries `repair_hidden: true` and
`repair_requires` instead. Each repair's `command`
renders for the caller's surface: a CLI command here, an MCP tool call on
`cruxible_next`.
Empty `items` means only that no work exists in the explicitly observed domains.
The text output ends with `Unobserved:` naming each domain it could not observe
and why (the file catalog could not be read, the access profile does not cover
instance sources, no projection markers were read). A domain with nothing to
observe is left out: with no file catalog (`files.yaml`), neither workspace
sources nor projections are named. `--json` keeps the full `unobserved_domains`
list.

Rows are typed: each carries `severity`, `reason`, `subject_identity`,
`related_identities`, `detail`, a `repair` (with a runnable `command` when the
operation's arguments name every operand), and any further `findings` about the
same underlying fact. Severity is `blocking`, `repair`, `warning` or `setup`,
in that order: `setup` is a choice the operator owns rather than a problem (a
Line accepted but not yet enabled, `line_not_enabled`), so it sorts after
every problem. A row also carries `since`, when the condition it reports
began, where state already records it: `line_not_enabled` (the Line's
acceptance), `line_disabled_by_upgrade` (the upgrade's acceptance),
`line_run_failed`, `line_coverage_gap`, `trigger_instants_missed` (the first
missed instant), `line_work_pending`, the new-evidence
rows (the attestation), `proposal_awaiting_approval` (its admission),
`prediction_settleable` (the window's close) and `claim_conflicted` (when the
newest contender or their ClaimType took its current form, so the contest
has held at least that long). Other rows leave it out. `since` is not part of
`item_id`; a delta carries a row whose `since` alone moved, under the same
`item_id`. `--delta DIGEST` returns only the rows added or removed since that
earlier queue (and kept rows whose `since` moved), when the daemon still
remembers it; otherwise it returns the whole queue.

Results are paged. `--limit` sets the rows per page (default 100, at most 1000),
and `total_items` counts every row of the answer, so page one already gives the
queue's size (or, on a delta, the number of changed rows). While more rows
remain, `next_cursor` is set and the CLI prints `Next: --cursor CURSOR`. A
cursor carries the evaluation time, coordinate, attestation head and delta base
of the page that minted it, so later pages read the same queue even as the
clock moves. `result_digest` names the whole queue on every page. If the queue
has moved since the cursor's first page, or a delta's base has been forgotten,
the request is refused with `cruxible.next.cursor_mismatch`. The repair is to
run `cruxible next` again without a cursor.

`--brief` prints one line per row: severity, reason, subject, and the repair
command if there is one. It also prints the status lines that need attention
and the next-page cursor, and leaves out repair details and findings.
A `claim_conflicted` row's repair retires one contender, and its `or:` line
retires the other; when a shared value field such as `topic` separates the
contenders, revising them into distinct qualifiers is offered as well. In the
text output, a row lists its alternatives as `or:` lines under `repair:`, and
a row about a Claim can carry its Subject and predicate in parentheses after
the identity.

A `proposal_stale` row is exactly a `proposal list` entry with status
`awaiting_readmit`: a candidate neither accepted, refused nor withdrawn whose
parent is no longer the coordinate's semantic root, AND for which accepted
history changed, since its base, a path its change set touches or is judged
under: the Claims it writes or retires and their slots, the Subjects it creates
or links, its ClaimTypes and pinned definitions, the approval policy, and a
settle's Mandate. `detail.stale_paths` (and the list entry's `stale_paths`)
names those paths. A proposal whose base merely moved is `open`: nothing it
touches changed, and approval or activation lands it at the head. The row names
the proposal's author in `detail.actor_id`; its repair is
`cruxible proposal readmit PROPOSAL_ID`, which only that author may
run (the principal `whoami` reports; a read with no principal shows none). An
approver who would sign it sees the same `proposal_stale` row with
`detail.awaiting: author_readmit`, no approve, and the readmit withheld as the
author's (`repair withheld: cruxible proposal readmit needs the proposal's
author (ID)`); once the author readmits, the successor shows as an ordinary
approval row. `proposal withdraw` is the alternative
when the change is no longer wanted. A readmission at the same coordinate, or a
withdrawal, closes the row; so does a readmission that still carries the
change: an accepted one supersedes the source for good, and a live one that went
stale shows as its own row instead.
A proposal a settle terminal made carries `detail.settle_submission` (`mode`
and `mandate_digest`). A `delegated` settle that went stale is automation that
did not finish: readmitting it re-evaluates it as an ordinary proposal that
needs approval, because the mandate authorized the submission it was, not a
rebased one, so its repair says so.

A `proposal_awaiting_approval` row is an open candidate (on the coordinate's
semantic root, or behind it with nothing it touches changed since its base)
whose approval requirement is not yet met, and
which you could approve. "You" is the daemon's authenticated caller: the
principal `whoami` reports. It must be active and `ordinary` in the accepted
registry, must not be the candidate's author, and must not have approved it
already. The caller is never a request field, so a queue read by an unattributed
request, or by a caller who is not a registered principal (an auth-off daemon's local
`operator`, say), has no such rows. The repair is
`cruxible proposal approve PROPOSAL_ID --signer-id PRINCIPAL`. Add
`--key` with the path to your signing key: it stays in your own custody and the
daemon never learns where. When the candidate's Claims match earlier refusals
(see [Earlier refusals of the same statement](#earlier-refusals-of-the-same-statement)),
the row's detail counts them as `prior_refusal_count`, on this row and on the
stale and awaiting-activation rows alike. Your approval closes the row. So does another
signer's approval that meets the requirement first, because the candidate then
needs activation, not more approval. A compiler upgrade settles only with at
least one signed approval, even under a policy that asks for none, so while it
carries no signature it is a `proposal_awaiting_approval` row for every active
ordinary principal, its author included, whose signature settlement would count.

A `proposal_awaiting_activation` row is one of your own open candidates whose
parent is the coordinate's semantic root and that needs no approval, or whose
approval requirement other signers have met (and, for a compiler upgrade,
that carries a signature): activation is all it waits on.
"Your" is the same authenticated caller; nobody else's queue lists it. The
repair is `cruxible proposal activate PROPOSAL_ID`, which closes the row. Your
candidate still waiting on others' approval is listed in their queues as
`proposal_awaiting_approval`.

A `kit_resume_blocked` row is a recorded `kit add` whose provider installs
activated but whose definitions were refused at the head the resume ran on
(another kit took a definition over, the principal who ran it can no longer
author, or another refusal `detail` names). Its repair is `cruxible kit add`
with the recorded source, a preview of the add at the current head. A kit
still waiting on an install that was rejected or withdrawn is shown by `kit
status` only.

A `mandate_expiring` row is a live, unsuspended ProcedureMandate whose
`expires_at` falls after the evaluation time and within the clamped lead time
`min(--expiring-within, ttl / 4)` (so short-lived mandates do not warn right
after creation). Renew the mandate in place (e.g.
`tx.renew_mandate(...)`, or a `procedure_mandate` definition via
`cruxible write`) so its window
reaches past the lead time, or retire it, to close the row.

By default, rows held by active operational work leases are omitted and counted
in `leased_count`; pass `--include-claimed` to include leased rows with their
active `lease` metadata. Pass `--skip-workspace-scan` on fast follow-up polls to
skip local floor and source scans (a skipped scan leaves workspace domains
explicitly unobserved).

## lease

~~~text
cruxible lease claim ITEM_ID [--ttl SECONDS] [--json]
cruxible lease renew ITEM_ID [--ttl SECONDS] [--token TOKEN] [--json]
cruxible lease release ITEM_ID [--token TOKEN] [--force] [--json]
cruxible lease policy [--default-ttl SECONDS] [--max-ttl SECONDS] [--json]
~~~

Reserve, renew, or release operational work-queue leases on a `NextItem.item_id`
using server-time TTLs so multiple agents do not claim the same work row at
once. `lease claim`, `lease renew`, and `lease release` require
`GOVERNED_WRITE` for your own principal; `lease release --force` and
`lease policy` require `ADMIN`. Passing neither `--default-ttl` nor `--max-ttl`
to `lease policy` reads the current instance bounds (defaults 300s / 3600s).

## duplicates

~~~text
cruxible duplicates --kind KIND [--limit N] [--cursor CURSOR] [--json]
~~~

`duplicates` is the post-hoc duplicates audit: computed on demand, never on
the write path. For one Subject kind it lists
what is equal under a broad comparison (NFKC, casefold, punctuation stripped,
whitespace collapsed and trimmed, plus the alias graph) but distinct under the
declared rules: Subjects whose ids or aliases meet (`subjects` groups), Subjects
of a `hint` kind holding one canonical key (`keys` groups), and live
values of one literal predicate that meet but differ under its canonical form
(`values` groups, naming the form). Cruxible proposes no fix; each group names its
resolutions. Merge two Subjects by adding a `semantic.alias` to the one that
stays and retiring the other (`cruxible retire KIND/ID --with-claims`); keep them apart by asserting
`semantic.distinct_from` between them: no group ever holds a pair asserted
distinct (a key's Subjects are taken in path order, and each joins the first
group holding no Subject it is asserted distinct from), though each may still
appear in a group with a third Subject. Unify values by a governed ClaimType
succession declaring a wider `canonical_form` (dependents re-authored). The
audit reads at most 50,000 rows in all, one budget shared by its reads --
Subjects, aliases, `distinct_from` relations, key Claims, values -- each asking SQL for no
more than what remains; when the budget runs out it says so
(`budget_exhausted`) and the groups cover only what was read. `scanned` counts
the rows each read returned. It pages
(default 25 groups, at most 200), recomputing within the same bound for
each page.
A cut page has `truncated: true` and a `next_cursor` for `--cursor`, which
continues only while accepted state is unchanged; otherwise it is refused as
`cruxible.list.cursor_stale`. SDK: `cx.duplicates(kind)`.

## audit

~~~text
cruxible audit [--claim-type ID]... [--subject-kind KIND]...
  [--max-rows N] [--max-bytes N] [--access-profile FILE]
  [--cursor FILE] [--json]
~~~

Returns a deterministic Claim verification patrol ranked by the exact integer
product of stake, weakness, and verification recency. The text output leads
each row with `subject  field = value  [CLM-…]`, then its factors. Every row includes all
factor values and mechanical evidence references; it never includes a repair
recommendation and never executes a Procedure. A successful read appends one
idempotent completed-run record to the daemon-local operational store so
`audited_through_generation` means completed coverage rather than silence.
Audit reads do not create qualifying consumption touches or change governed
state. Follow `next_cursor` only while its accepted coordinate, evaluation time,
scope, and operational input head remain unchanged.

## set, add, retire, rebind, repin and write

~~~text
cruxible set SUBJECT FIELD (VALUE | --none) --because TEXT
  [--evidence-file PATH#ANCHOR|PATH:LINE|PATH:START-END | --capture CAP-HANDLE|DIGEST | --evidence-contract NAME
   | --section FILE#Heading/Path [--section-body TEXT|-] [--own-words]]
  [--role ROLE] [--contend] [--expect VALUE... | --expect-absent]
  [--based-on CLAIM_ID... | --clear-based-on]
  [--workspace-root DIR] [--dry-run] [--no-accept] [--at GIT_OID] [--json]
cruxible add SUBJECT FIELD VALUE [--none] --because TEXT
  [--evidence-file PATH#ANCHOR|PATH:LINE|PATH:START-END | --capture CAP-HANDLE|DIGEST | --evidence-contract NAME
   | --section FILE#Heading/Path [--section-body TEXT|-] [--own-words]]
  [--role ROLE] [--expect-absent] [--based-on CLAIM_ID... | --clear-based-on]
  [--workspace-root DIR] [--dry-run] [--no-accept] [--at GIT_OID] [--json]
cruxible retire TARGET [FIELD [VALUE]] --because TEXT
  [--reason was-rescinded|was-wrong|superseded] [--expect VALUE]... [--with-claims]
  [--dry-run] [--no-accept] [--at GIT_OID] [--json]
cruxible rebind CLAIM (--file FILE#ANCHOR | --section FILE#Heading/Path | --capture CAP) --because TEXT
  [--citation HEX] [--workspace-root DIR] [--dry-run] [--no-accept] [--at GIT_OID] [--json]
cruxible repin [TARGET...] [--all-unchanged] [--from-upstream REF] [--allow-value-changed] --because TEXT
  [--dry-run] [--no-accept] [--at GIT_OID] [--full-ids] [--json]
cruxible write FILE [--because TEXT] [--based-on CLAIM_ID]... [--workspace-root DIR]
  [--dry-run] [--no-accept] [--at GIT_OID] [--json]
cruxible write --example
cruxible write --schema
~~~

`repin` updates stale `based-on` pins onto current upstream versions in one
atomic closure (up to 500 Claim revisions) without restating values,
re-specifying evidence, manufacturing re-observations, or re-binding citations.
`TARGET` accepts Claim IDs (`CLM-...`), `kind/id#field` slots, or whole Subject
refs. `--all-unchanged` repins only proven meaning-preserving upstream changes
(same canonical value and unchanged enum member description, ordered enum rank,
role, qualifier, and effective interval); `--from-upstream REF` selects stale
dependents of one upstream Claim. Any semantic or value change classifies as
`value_changed` and requires `--allow-value-changed` with unambiguous Claim
targets (never whole-Subject expansion, `--all-unchanged`, or
`--from-upstream`). Retired, contested, non-supported, or historically
unverified upstreams are always refused, and Claims with stale, drifted,
contested, or version-bound-only evidence are left untouched.

`set` and `add` take `--section FILE#Heading/Path` to cite a section (with
`--own-words` when its text is yours), as `rebind` and `claim attest` do. With
`--section-body TEXT` (`-` reads stdin) the same write appends that heading
with the body, under its parent headings, and cites the new section: the
one-step form of the `docs` op below, for reasoning longer than a 280-character
`--because`. The parents must exist (a new file takes a root heading), and the
outcome reports the file write (`docs`) as `write` does.

`write` accepts `docs` with heading paths as lists. Append adds a child subtree
(`under: []` appends at EOF); replace replaces a subtree (`section: []` selects
the preamble after frontmatter). Optional `expect` is the prior subtree digest.
Only an append at the root (`under: []`) creates a missing file. An append
`under` a heading needs the file and that heading to exist, and replace needs
the file: otherwise the write refuses `cruxible.doc.section_not_found` and writes nothing.
To start a file under a heading, append the heading at the root first.
A created file contains your text, including any frontmatter you supply, and
gets a catalog entry. No `type` option is inferred.
An operation may declare an `id`; `{kind: section, ref: ID}` cites the section
that operation authors, including a replacement's new heading or preamble.
IDs must be unique in the payload. Unknown refs and refs combined with explicit
`file` or `section` refuse before submission. Explicit `file` plus `section`
continues to cite other sections. Adapters resolve refs before sending observations.

```yaml
because: Record the rationale and its Claim together.
docs:
  - op: append
    id: basis
    file: notes.md
    text: "# Decision\nThe work is ready because the checks passed.\n"
changes:
  - op: set
    subject: project.work_item/wi-1
    field: status
    value: ready
    evidence: {kind: section, ref: basis}
```

A change may cite any workspace file by its path or by its catalog name
(`suppliers/acme-2026.md#bp-1142: Front brake pads`, or `acme.quotes#bp-1142:
Front brake pads` once the file is catalogued as `acme.quotes`; file or
section evidence, in `write`, or `set` and `add` with `--evidence-file`). The
same rule holds everywhere a file is named: `rebind --file/--section`,
`claim attest --evidence-file/--section`, `note`, `link` and `cx.file`. A path
that exists wins; otherwise a catalog name maps to the file it locates. A file the
catalog does not name yet is catalogued once the write is admitted, as `files
add` would, and the outcome lists it (`catalogued`). The catalog keeps a
derived name for it (`doc-` and its path), a stable handle mapped to the
file's current path, so citations survive the file moving; you go on citing
and reading it by path. To choose the name instead, catalogue the file first
with `files add NAME PATH`. A dry run says `would catalogue` and writes
nothing, and a refused write catalogues nothing. A derived name already bound
to another file refuses `cruxible.doc.catalog_name_exists` before anything is
sent, with the repair to catalogue the file under a name of your own and cite
it. A path outside the workspace, a missing file and an anchor not found
exactly once refuse, each with a repair.

The anchor in `PATH#ANCHOR` is text on one line (the form is
`^[^#]+#.+$`, so a newline in it fails the request's schema), found exactly
once in the file, and those bytes are what the Claim cites. You can also cite
one line or a multi-line range without quoting text using `PATH:LINE` or
`PATH:START-END` (1-indexed inclusive, capped at 200 lines / 16 KiB; in `write`
YAML/JSON and MCP, pass `{kind: file, file: PATH, lines: N}` or
`lines: [START, END]`). The client resolves the lines from disk, checks that
the extracted bytes occur uniquely in the file (refusing with a widen-range
repair otherwise), and sends those content-anchored bytes to the daemon so
unrelated edits earlier in the file never cause false drift. In a Markdown page
a `section` citation cites a heading's whole body instead. A line or anchor
that appears more than once in the file cannot be anchored, since any text
taken from it is found more than once: the write refuses with the occurrences'
byte offsets (`anchor resolved to N occurrences at byte offsets [...]`). Anchor
a nearby line or widen the range until it is unique.

Use `write - --workspace-root DIR` for stdin, `write --example` for a worked
FILE to start from (a `docs` append, a `create` named by `{"created":
label}`, a `set` with `file` evidence, `role` and `based_on`, and a `set`
citing the appended section), and `write --schema` for the payload schema.
With a code environment, the typed SDK through `cruxible python` writes the
same changes without hand-written JSON. Docs-only writes create no change set. Accepted and
awaiting-approval outcomes write files; dry runs and refusals do not. Inspect
`docs[].written`, digests, refusal/repair, and `next`: post-admission conflicts
retain Claims but leave the file untouched. Projection blocks and paths under
`.cruxible` or `.git` refuse. Document targets name `files propose`. A
refused document change prints `refused (not submitted)` with its code (such
as `cruxible.doc.section_changed` or `cruxible.doc.projection_edit`) and a
repair for that code.

`set` puts VALUE in FIELD of SUBJECT (`kind/id`). On a single-value field it
replaces the live value: the Claim it revises is found for you. SUBJECT
`kind/<text>` naming no Subject of a one-key kind (see Subject kinds under
`authoring`) is created by that key in the same change set -- or resolves to the
Subject already holding it; any other kind refuses with the creation shape to
author. `<text>` is the key value as written, in any case or spelling its key
ClaimType's canonical form reads (`set security.vulnerability/CVE-2021-44228
...`): no reference parser on the CLI, MCP, HTTP or the SDK holds it to the id
grammar, and `get`, `query --where`, `inbox link --subject` and authoring Claim
subjects resolve it the same way. The change names the Subject written by its id. A Subject-valued VALUE
must already exist. FIELD is a field of the kind as
`orient` names it, or the full predicate. VALUE is text: an enum member, an
integer or `true`/`false` for such fields (values are booleans, integers or
text; a field cannot be defined with a non-integer `number`), a Subject as `kind/id` (`@kind/id`
names the same Subject, in SUBJECT too), or for a `key<K>` field a key of kind
K, checked with K's identity rules as authoring checks it (a key not in
canonical form refuses `canonical_form_failed`). Prose belongs in a Document section:
use `files propose` for Document changes, then cite the section as evidence for
a bounded Claim value (see `write` above). The default evidence
is `--because` as self evidence; `--evidence-file` cites text found once in a
workspace file, read on this side (a file the catalog does not name is
catalogued by the write, as below). A quoted code line is a pointer for
reviewers, not a witness that resurfaces the judgment: a judgment that depends
on code cites a check result where one exists (a scanner's finding, by
`--capture` or `--evidence-contract`), while prose keeps quote and `--section`
citations. `--capture` cites an existing
Capture by its sha256 digest or its handle `CAP-<12+ hex>` (a digest prefix
unique among the verified Captures the instance holds, cited or not; ambiguous
or unknown handles refuse with the nearest handles). A Capture under a
daemon-fetched contract verifies for a new citation only when the journal
records a run producing it; otherwise the write refuses
`cruxible.authoring.capture_production_unproven` (or
`capture_v1_citation_refused` for a version-1 envelope). `--evidence-contract NAME` cites the newest verified Capture of
that CaptureContract about SUBJECT, cited or not: the newest reading of a
source an accepted Claim on SUBJECT cites (the same source identity and
selector, read again), or one whose own source names SUBJECT. The lookup seeks
the index the body store keeps of every Capture it holds, by source, never by
walking the body store or the contract's Captures; with none it refuses
`cruxible.write.contract_capture_not_found`. When the newest reading does not
verify it refuses `contract_capture_unverified` naming it, never citing an
older one in its place. Only a Capture committed as exact
bytes can back a Claim: when the newest is a canonical value (as the external
record reader commits records) it refuses `contract_capture_not_citable`
naming it, or cites an older exact-bytes Capture with a
`newer_capture_not_citable` warning. Either resolves to the digest
before the write is lowered, and the change prints the Capture as
`evidence CAP-<12 hex>`. The write accepts in the same call when the approval policy and your
tier allow it; otherwise it prints why on an `awaiting:` line (for example
`independent approval; approvers: reviewer`, or `activation; your tier cannot
activate`) and the next command. `--no-accept` only proposes. `--dry-run` runs every check and writes
nothing; pass its coordinate back as `--at` to refuse
(`cruxible.write.slot_changed`) if the field moved since. `--expect VALUE` is
the compare-and-set by value: it refuses `cruxible.write.slot_changed`, showing
what the field holds, unless it holds exactly VALUE (repeat `--expect` for every
value of a many-valued field); `--expect-absent` expects the field to hold
nothing. Both compose with `--at`. Each change prints
before and after, its Claim and its verdict; a verdict other than `supported`
prints a warning with its repair.

`--based-on CLAIM_ID` (repeatable) names a Claim the value was judged from: the
Claim is pinned at its current version (a `based-on` pin, compiler revision 74).
Revising or retiring that Claim later never retires this one; `next` lists it
as `claim_dependency_stale` until it is set again with `--based-on` the same
Claim (pinning its current version), set with `--clear-based-on` (dropping the
pins), or retired. A revision without either keeps the pins it had. A Claim
named must be live and not the one written (`cruxible.authoring.based_on_not_found`,
`based_on_retired`, `based_on_self`); an instance still on revision 73 refuses
the option (`based_on_requires_compiler_upgrade`). On `write`, `--based-on`
applies to each set and add change whose own `based_on` is unset.
`--based-on SUBJECT#FIELD` (for example
`sec.finding/acme-cve-2026-1234#kev_status`; the field short or as its
predicate, the Subject by id, alias or key) names that field's one live Claim at
the write's base, less any the same write retires; the write pins its
`CLM-...` id, never the shorthand. A field holding none refuses
`cruxible.write.based_on_not_found`, one holding several refuses
`cruxible.write.based_on_ambiguous` listing their ids, and an unknown Subject or
field refuses as `set` does (`subject_not_found`, `unknown_field`). In a write
file the shorthand reads the field as the whole write leaves it: a set or add of
the same write to that field is the Claim pinned (a revision under its id, a new
Claim under the id the write mints for it), staged before the Claim that rests
on it, and `LABEL#FIELD` names a field of the Subject a create change labels.
Pinning the field a change itself writes refuses `based_on_self`, and changes
resting on each other refuse `cruxible.write.based_on_cycle`.

A none states that a field holds nothing: an inverse Claim, on a ClaimType
whose `inverse` declares how (any other refuses
`cruxible.write.inverse_undeclared`). `set SUBJECT FIELD --none` replaces the
live value of a one-valued field with a none (the same Claim, revised), and
`set SUBJECT FIELD VALUE` over a none replaces it back. `add SUBJECT FIELD
VALUE --none` says a many-valued field does not hold VALUE (a Subject as
`kind/id`, or the key value an `object_key` inverse names); a value of that
unit still live refuses `cruxible.claim.polarity_conflict`, so retire it in the
same `write` file (`{"op": "retire", "target": CLAIM, "reason":
"superseded"}`) beside the add. In a `write` file or over MCP, HTTP and the
SDK, a none is the value `{"none": null}` (one-valued) or `{"none": VALUE}`
(SDK: `NoneValue(none=...)`); the shape must fit the inverse's unit, or it
refuses `cruxible.write.none_needs_key` (a many-valued field's none names the
VALUE it does not hold) or `cruxible.write.none_key_not_admitted` (a
one-valued field's none covers the whole field: `{"none": null}`). Only
evidence one of the inverse's `evidence_rules` admits establishes a none:
`--because` alone refuses `cruxible.write.none_needs_evidence`, naming the
contracts to cite, unless such a rule admits own words. A Procedure that
states a none again for the same unit revises the live one with the fresh
evidence. A none goes stale on the
inverse's own `stale_after` when it declares one, else on the type's. Reads
list a field's live nones beside its values (`get`: `nones`, each with its
verdict and flags; `query`: a row's `nones` by column), never as a value, and
`--follow` never traverses a none in either direction; a field with no value
and no current none is unknown.

`add` puts one more VALUE in a many-valued FIELD, beside the values already
there. A value already live in the same role restates that Claim: on evidence
of content it already cites the same way it is answered as done (already live);
on new evidence (other `--because` words, another Capture) that Claim's evidence
is refreshed, never a second Claim written. A `set` or `add` whose every change
restates a live value in the same `--because` words answers `unchanged` and
writes nothing (no proposal, no generation); the same content under a cited
Capture is a re-observation, recorded as before; `--expect-absent` refuses it
instead (`cruxible.write.value_already_present`). `retire` ends one live
Claim, named by ID, by SUBJECT FIELD when that field holds one value, or by
SUBJECT FIELD VALUE for one of several (`cruxible retire catalog.part/bp-2210
fits catalog.vehicle/honda-civic-2019`; in a `write` file, a target
`{"subject", "field", "value"}`); the
Claims that depend on it retire with it; `--expect` compares the field's values
as on `set`. TARGET alone as `kind/id` retires the Subject itself, with its key
Claims: its other live Claims retire only with `--with-claims` (otherwise it
refuses `cruxible.write.subject_has_claims`, listing them), and a Claim of
another Subject whose value it is refuses `cruxible.write.subject_referenced`
until that Claim is re-pointed or retired. `rebind` re-cites CLAIM, whose cited
text drifted, on the text it rests on now (FILE is a catalogued file's path or
catalog name): the statement stays, the drifted citation is replaced, and
history shows one `rebound` revision of the same Claim.
`--capture` replaces a Capture citation with a fresh Capture under the same
CaptureContract (by default the Claim's one evidence citation under it): how a
Claim whose Capture body was erased moves onto a new observation.
`write` applies a
FILE (YAML or JSON) of changes as one change set: `{"because": ..., "changes":
[...]}`, or a bare list with `--because`, each change
`{"op": "set" | "add", "subject", "field", "value"}`,
`{"op": "retire", "target"}`, `{"op": "rebind", "target", "evidence"}` or
`{"op": "create", "label", "subject_kind", "key"}`. `add` puts one more value in
a many-valued field; two adds on one field land in one change set. A `create`
makes a Subject of any declared kind: `key` is a one-key kind's value, a
mapping of each key field to its value (`{"name": "honda-civic-2019"}`; a
field by its name under the kind or its full predicate, a pair's end as
`kind/id` or `{"created": "<label>"}`), the full form `[{"predicate",
"value"}, ...]`, or absent for a minted kind. A key of no known shape refuses
naming the shapes, with an example. The write's other changes name it `{"created": "<label>"}`, as
their `subject` or as a Subject `value`, in any order. A key one live Subject
holds lands on that Subject and creates nothing (the outcome says `create
<ref>: existing`, so running a seed again answers as done); `"expect_new":
true` refuses `cruxible.write.subject_exists` instead, several holders refuse
`cruxible.subject.key_ambiguous`, and `"create_new": true` makes a further
holder of a `hint` kind's key. A minted id comes from the submitted change, so
a `--dry-run` names none. A top-level `"subject"` is the
Subject of every change that names none (a retire's target may then be
`{"field": ...}`); a change's own subject overrides it, and a change with
neither refuses `cruxible.write.subject_required`. `--schema` prints what FILE
holds; `write -` reads the change set from stdin, so a heredoc or a pipe needs
no file. A refusal prints its code, the nearest valid names and the repair, and
exits 1.

One unified write lane changes accepted state. Single-change helpers (`set`,
`add`, `retire`; SDK `cx.set`,
`cx.add`, `cx.retire`) and multi-change or definition writes (`write`; MCP
`cruxible_write`; SDK `with cx.tx(because=...) as tx:` with `tx.schema`,
`tx.add_definitions`, `tx.put`, `tx.update`, `tx.retire`, `tx.stage`, and
`tx.note`) all submit through `POST /write`: atomic, one proposal under the
approval policy, one generation, one `because`, one dry-run preview. Each lands
in the same call when policy and tier allow, or waits for review and
activation. ClaimTypes also keep `claim-type migrate` and `claim-type retire`
(plus `cruxible vocabulary`) for vocabulary evolution that disposes dependent
Claims.

## note, link, backlinks and section

~~~text
cruxible note FILE --text TEXT [--under Heading/Path] --about KIND/ID [--about ...] --because WHY
cruxible link FILE#Heading/Path --about KIND/ID [--about ...] --because WHY [--unlink]
  [--workspace-root DIR] [--dry-run] [--no-accept] [--at GIT_OID] [--json]
cruxible link FILE --guides ClaimType:NAME|Procedure:NAME [--guides ...] [--unlink]
  [--name NAME] [--workspace-root DIR] [--dry-run] [--no-accept] [--at GIT_OID] [--json]
cruxible backlinks [REF | --section FILE#Heading/Path] [--limit N] [--cursor C] [--at OID] [--json]
cruxible section FILE#Heading/Path [--workspace-root DIR] [--json]
~~~

`cruxible note` appends TEXT (which starts with its heading) to a workspace
Markdown file and links the new section `about` the named Subjects, in one
`write`: a note is a link, never a Claim. The section's bytes are retained as a
workspace Capture, the link lands as one governed note under the same approval
policy as any write, and the file is written once admitted. In a `write` FILE
the same link is an about change: `{"op": "about", "file", "section",
"subjects", "unlink"}` (or `"ref"`, a doc op's `id`); linking a section again
moves its note to the section's current bytes, and unlinking every Subject
retires it.

`cruxible link` adds or removes a link without editing the file. FILE is a
path or a catalog name. There are two links, in two lanes:

- `link FILE#Heading/Path --about KIND/ID --because WHY` links an existing
  *section* about Subjects: a note saying what that text is about. It is the
  about change above, as one `write` under the same governance; `backlinks`
  on the Subject lists it. The file must be catalogued (`files add`).
- `link FILE --guides ClaimType:NAME` (or `Procedure:NAME`) links a *whole
  registered page* to a definition as its review guidance. The link is
  recorded on the file's entry in `files.yaml` (`links`), and the Document's
  next revision is proposed from the file's current bytes plus its links,
  exactly as `files propose` proposes it; every later `files propose` keeps
  the links. `proposal review` and `backlinks ClaimType:NAME` show it. A page
  catalogued without a Document (one a write catalogued, `doc-<path>`)
  declares its Document in place under that name (kind `guidance`, title from
  its first heading, scope `guidance`), so the file still compiles to one
  Document. `files.yaml` is written only once the proposal stands (landed or
  awaiting approval): a dry run or a refused proposal leaves it unchanged. The
catalog lock is not held across the daemon call; an entry another command
changed meanwhile is left as it reads and the link exits 1 asking to run it
again (`catalog_conflict`). The proposal may already have landed: reconcile
the conflict (run the link again) before a later `files propose`, which
compiles the catalog's links. The page compiles alone, against only its own
accepted Document. A page `.cruxible/files.local.yaml` also catalogues
refuses `cruxible.link.file_overlaid` (the overlay's entry would hide the
links), and a path several entries locate refuses `cruxible.link.file_ambiguous`.

`--unlink` removes the named links. Arguments that mix the two refuse before
anything is sent, each saying which link is which: a Subject given to
`--guides` (`cruxible.link.guides_needs_definition`), a ClaimType or Procedure
given to `--about` (`cruxible.link.about_needs_subject`), a whole file given
to `--about` (`cruxible.link.about_needs_section`), a section given to
`--guides` (`cruxible.link.guides_needs_page`), and a file the catalog does not
name given to `--guides` (`cruxible.link.file_unregistered`, repair `files add`).

`cruxible backlinks REF` lists what points into a Subject (the notes and
Documents `about` it, then the workspace sections its live Claims cite) or into
a ClaimType or Procedure (the governed Documents linked `guides` it: review
guidance, also shown by `proposal review`). `--section FILE#Heading/Path` lists
the live Claims resting on that section. Each section row says whether the
section changed since it was cited, checked against the file in the workspace
(`changed_since_cited`, `unchanged`, or `unknown` when the file is not
catalogued here). Pages are bounded by `--limit`; `--cursor` continues one.

`cruxible section FILE#Heading/Path` reads one section of a catalogued
Markdown file, the locator `get`, `backlinks` and floor files print (FILE a
path or a catalog name; `FILE#` reads the preamble). It prints the section's
own body (its heading and prose, up to its first subsection) and the
subsections' locators; `--json` gives `file` (catalog name), `path`,
`section`, `digest` (sha256 of those bytes, as a citation or note records
them), `text` and `subsections`. It reads the workspace only. A miss refuses
`cruxible.doc.section_not_found` with the nearest heading paths and the
top-level headings; an uncatalogued file `cruxible.doc.file_not_catalogued`.

## get

~~~text
cruxible get REF [--detail summary|evidence|why|history|incoming|dependents|pairs|runs|backlinks|notes|proof|proof-full|proof_full|full|body]
  [--range START:END] [--output FILE] [--raw] [--limit N] [--cursor C] [--field FIELD]
  [--at GIT_OID] [--evaluation-time TS] [--json]
~~~

Reads one thing by any reference form you have seen: `CLM-...` (or a unique
prefix of at least four hex digits), `kind/id` or `Subject:kind/id`, a
predicate (full, or a dotted tail such as `status` or `work_item.status` that
names exactly one live predicate) or `ClaimType:<predicate>` (the same tails),
`Document:<name>`, `Procedure:<name>` (each slot with the capability it
names), `Capability:<name>@N`, `Contract:<name>@N`, `query:<name>`,
`CaptureContract:<name>`, `Trigger:<name>` (a live cadence or cron Trigger
adds `next_fire`, its next instant after the read), `Principal:<id>`,
`Provider:<name>` (each operation with what it serves and its source),
`ApprovalPolicy:instance`, `ProcedureRuntimePolicy:instance`, an artifact path,
or a proposal id or prefix, with or without `sha256:` (a proposal's status,
for a refusal its code, message and repair, and for a rejected or withdrawn
proposal who closed it, when and why). A built-in name resolves in the `cruxible.` spelling
cards print (`get CaptureContract:cruxible.coordinator-self-source-v1`): a ref
resolves as written first, and only on a miss through that printed spelling. Operational things resolve too: `ProcedureRun:RUN-…` (or
the bare run id) answers a run's state, outcomes and terminal detail;
`Line:<name>` (or the Line identity digest `next` names a due Line by, in full
or as a 12+ hex prefix) answers the Line's Procedure, its schedule kinds, each
Trigger aimed at it by name and version (with the `get Trigger:<name>` that
reads it), `sched` when a Runbook step runs it (each Runbook Trigger, compact:
`cron 0 14 * * * (Trigger:T via Runbook:R)`; its schedule kind then reads
`runbook`, never `manual`), its authority, `triggers_inactive: not enabled`
while Triggers aim at it but it is not enabled, its enablements (the principal kind, state and
stop reason, the pinned Line digest and Trigger versions, how far its daemon
matched (`evaluated_until`), and who enabled each: a runtime credential's id
and label only to that credential or an admin, otherwise
`enabled_by_withheld`), due and waiting occurrences and recent runs (`--detail
runs` pages all of the Line's runs, newest admission first, through the run
journal's per-Line index: each page reads only its rows, and a run admitted or
finished between pages is never repeated or skipped); `CAP-<12+ hex>` or `Capture:<digest>`
answers a Capture's contract and version, observation time, size, availability
and the Claims (and their Subjects) that cite it; `ResolutionContract:<name>`
answers the hypothesis Claim, window, rule and bound-window state; and
`Mandate:<name>` (or `ProcedureMandate:<name>`) answers the grant, validity and
state. Enablements, occurrences, runs, windows and capture availability are
operational state with no history: they are always read as of now at the
current head, whatever `--at` names, and the answer says so with `live`
(`as_of`: that head's 12-hex git oid and generation; `fields`: what was read
live). `orient` marks its runs, lines and predictions sections, and its map's
enablement attention and run counts, the same way. `--detail` picks the depth:
`summary` (default) prints a values-first card -- a Subject's Claims as an
aligned table, a Claim's value, verdict and flags (`stale`, `contested`,
`contradicted`, `uncovered`, `unsure_hold`) -- `evidence` lists a Claim's captures by
CaptureContract name and version, its attestations and rationale, `why` and
`proof` print today's explanation and full envelope, `history` lists revisions
newest first with values, who changed them and why (`--limit`, default 20, per
page; a cut page prints the `--cursor` command that continues it), `incoming`
pages the live Claims that point at a Subject the same way, `pairs` pages the
pair Subjects it is an end of (by pair kind and key part; see Pair Subjects),
and `body`
prints a Document's bytes. A Claim's revision says what it did -- `stated` (its
first), `changed`, `reobserved` (the same value on new backing) or `retired`
(with `was-rescinded`, `was-wrong` or `superseded`) -- and every revision its
`reason`: the Procedure item's own reason when a Procedure proposed it, else
the rationale of the change set that accepted it (a write's `--because` with
any per-retire note), cut past 500 characters (`get <proposal>` reads it whole),
or none when no single admission accepted it. A Subject's history is its
fields' events: its shell's own revisions, then one page of changes to its
fields grouped by field, each field's value timeline (`changed  grace ->
linus`, `stated ... (contends with a live value)` for a competing value in a
single-value field); `--field FIELD` narrows them to that field's events, without the
shell's revisions. Locating a page
reads the Subject's own Claims and revisions; only the page's revisions are
read. A body over 64 KiB needs `--range`. A summary cuts a string
value over 2048 characters, says how long it is, and names the read that shows
it whole (`cruxible get CLM-… --detail evidence`, `--raw` for un-truncated verbatim
text, or `--json for all` when the
cut value has no single Claim). A Subject card that cuts a many-valued field
adds one line, `cruxible get SUBJECT --json`, whose result carries every value
with its Claim ID. Subject rows carry the Claim id behind each value. A
`kind/id` ref ending in `.json` (such as an SBOM file name used as an id) reads
as the Subject when its first segment names a declared SubjectKind, unless that
exact path is an accepted artifact. A
summary's coordinate is the git oid's 12-hex prefix and the generation; the
full accepted coordinate is under `--detail proof`. On a Claim, `--detail proof`
is a summary (its verdict and each cited Capture on one line: `CAP-` handle,
admission status, contract and role); `--detail proof-full` (aliases: `proof_full`, `full`)
is the whole envelope and facts. `--at` takes a git oid, a
unique 12+ hex prefix of one, or a generation number, so either half of a
printed coordinate reads back; each history row prints both (`seq N at
<12 hex>`). History rows are ordered by generation; the time each shows is
`proposed <time>` (JSON `proposed_at`), when its change set was proposed, since
the instant of acceptance is not recorded. An all-digit value of 11 or fewer characters is always a
generation, never an oid prefix; twelve or more digits are a prefix. Evidence
names each Capture by its `CAP-<12 hex>` handle, which `get` and `capture read`
both accept, labels a copy by origin (`own words (N bytes)`, `own words in FILE (N bytes)`
for your own words found in a file, `location in FILE` for a copy that records
where cited text sits) and says
whether the verdict reads it: `admitted`, `not admitted` (offered as evidence,
refused by the ClaimType's rule) or `not evidence` (a copy the rule does not
admit; a location row omits it). It lists the Claim version's attestations, accepted ones and the
events `claim attest` recorded, each with whether it counts toward the
verdict and why (`--detail why` carries the same as `attestation_accounts`).
A `ClaimType:` or `Procedure:` card lists up to five governed Documents that
guide it (`guidance`: each `Document:<name>` and its title), read from the
backlink index for that one target; when more guide it, `guidance_total` says
how many and `next` names `cruxible backlinks REF`, which pages them all. A
`Document:` card lists up to five of its own links (`links`: relation and
target); past five, `links_total` says how many and `next` names `--detail
proof`, whose envelope carries every link. A card read with `--at` names
either read with the same `--at`, so it answers the generation the card cut.
A card with none has no such field.
A Subject card lists up to five live notes about it (`notes`: each note's
handle, `file` and `section`, the cited digest and, beside the workspace,
`drift`), pointers only, never the section's prose; past five, `notes_total`
says how many. `--detail notes` pages every note with `next: cruxible section
FILE#Heading/Path` for each.
A wrong or ambiguous REF
refuses with a code and the nearest names. `--json` prints the whole structured
result. A dotted tail is
shorthand for the live vocabulary: it matches live predicates only, so a tail
only a retired ClaimType ends in refuses `cruxible.get.ref_not_found`, and when
a live and a retired predicate share a tail it names the live one. The exact
predicate, bare or `ClaimType:<predicate>`, reads the definition whatever its
lifecycle.

## status

`cruxible status` is an alias for [orient](#orient). Use `cruxible status --json`
for the accepted generation and its attention summary. Run `cruxible next --json`
for individual findings and blocking status.

## orient

~~~text
cruxible orient [--kind KIND | --section SECTION]
  [--limit N] [--cursor C] [--at GIT_OID] [--evaluation-time TS] [--json]
~~~

The map of accepted state, in one call. With no option it prints each Subject
kind with its live Subject count and its predicates (short name, cardinality,
type or enum members, and the CaptureContracts whose evidence the ClaimType
admits, by name), the artifact counts, the named queries with their parameters,
who you are and whether you can author (when not, the same `authoring_refusal`
code, detail and repair that `whoami` reports), what the `next` queue
holds (its problems as `next_items` and the first of them in `top`, its setup
rows apart as `setup_items`), and the next commands to run. `next_items`
counts accepted state (`next_scope: accepted_state`, and the text line ends
`(workspace rows not counted: next)`): rows about your workspace, such as a
Claim whose cited file changed, are only in `cruxible next`, which reads the
workspace. Attention is the
live queue, so `--at` an earlier generation omits it and prints `attention: head
only` (`attention_scope: head_only`). When any Line was ever enabled, attention
counts the enablements as the instance's Line consumer reports them (running,
stalled, stopped) and names up to three stalled or stopped Lines with the stop
reason, for any caller of the instance, without daemon scope; it also notes
when enabled Lines have no consumer loop running here and when the provider lane
is unavailable.

`--kind` reads one kind in full: every predicate with its roles, freshness
horizon, live Claim count and how many of the kind's Subjects hold a live value
(`subjects_with_value`; both counts come from counters Claim writes maintain,
never a recount), the predicates of other kinds that point at it
(`incoming`, full names: follow one backwards with `query KIND --follow-in
PREDICATE:alias`), plus up to five sample Subject IDs. A kind that
does not exist is refused as `cruxible.orient.kind_not_found` with the nearest
kinds. `--section` pages one artifact family as compact rows; follow
`next_cursor` with `--cursor` while `truncated` is true. `--section
subject_kinds` lists each live SubjectKind and how a new Subject of the kind is
named (`keys: <key ClaimTypes> (unique|hint)` or `minted`), and `--section
claim_types` each live ClaimType in full; a row an installed kit owns names it as
`kit` (the kit whose receipt records the definition), as do the `get
ClaimType:` and `get SubjectKind:` cards. A full ClaimType descriptor (here and
under `--kind`) and the `get ClaimType:` card also carry `contention` (the
resolution `selector`, `on_conflict`: `unresolved` or `refuse`, and the
admission policy's `corroboration` and `freeze` requirement counts when there
are any), `format` (10 for `cruxible-claim-type-v11`), the accepted `revision`
and the ledger `path`. `--section runs` lists
Procedure runs, newest admission first, each with its Procedure, status,
admission time, Line and finished-node count, and `--section running` lists
only the runs still running. Both page by the admission's immutable position,
so a run admitted or finished after the first page is never repeated or
skipped; status is shown, never part of the order. Read one
with `cruxible get ProcedureRun:RUN-...` (or a `RUN-` prefix of 12+
hex): nodes done over the graph's nodes, the node a running run is on,
elapsed time (against the read's evaluation time while it runs, the measured
wall clock once it finished), the last finished nodes, the Line, occurrence and
enablement that admitted it, and the receipt digest once it is terminal. Per-node
durations are not shown: every journal record of a run carries the run's
evaluation instant.
The other operational sections page the same way: `lines` (each Line's
Procedure, trigger -- its Triggers' schedule kinds, `runbook Trigger:NAME` when
only a Runbook's Trigger runs it, or `manual` -- authority, latest enablement
state, `triggers_inactive` when its Triggers do nothing because it is not
enabled, and due/waiting counts; the text prints them under a header row),
`captures` (the Captures accepted Claims cite, newest first, keyset-paged,
each as its `CAP-` handle), `capture_contracts` (version, grade, how many
ClaimTypes admit each), `predictions` (each live ResolutionContract with its
bound windows by status and the next close) and `mandates` (grant, state,
expiry, and for a settle grant its typed `scope` -- each `{claim_type,
changes, value, binds}`, where `changes` names per change kind the evidence
bases that settle (`extracted`, `measured`, `derived`, `absence`) -- its
`condition_query`, the Subject kinds it may create
and `suspended` when its kill switch is on; the `get Mandate:` card adds the
`subject_scope` and the whole `condition`: query, binding parameter, fixed
parameters, required fields and fallback). The default map counts each family under `Artifacts` and never
inlines their rows; each section suggests the `get` of its first row.
`--section generations` is the ledger's timeline: accepted generations newest
first from the answer's own (or `--at`), each with its sequence and git oid,
acceptance time, change-set digest, the proposal it accepted (`get` it for the
changes), the proposer, the approving signers, the change set's `because` (cut
at 500 characters) and its member count. It pages by sequence, so a page reads
only its own generations; pass a row's sequence back as `--at` to read state as
that generation left it.
`--section activity` is what just happened, newest first, across the ledger
and the operational journals: one row per `event` -- `generation_accepted`,
`occurrence_due`, `occurrence_lapsed`, `line_state_changed` (a Line's
enablement moving between `running`, `stopped` and `disabled`), `run_started`,
`run_finished` (with the runs section's `status` and `elapsed_us`, the
run's observed wall time), `capture_landed`,
`capture_erased`, `inbox_posted` (a new item) and `inbox_disposed` -- each with
its `at` and the `ref` that reads it (`ProcedureRun:`, `Line:`, `Capture:`, the
proposal, or the inbox item's `INB-` id). It is operational state, read live at
the current head, and pages by key: each source is read through its own index,
at most a page plus one row each, and only the page's rows read payloads, so a
page costs its rows; a record landing between pages is never repeated or
skipped. A run records every event at its evaluation instant, so a finish
carries its start's `at`. A generation is placed no earlier than any
accepted before it, whatever its candidate timestamp says (its `at` is still
that timestamp). A record whose payload is lost still lists, marked
`unavailable` (or as `record_unavailable` when what it said is unknown).
`--section sources` lists each logical source runs have landed Captures
from, cited or not, by name: `{logical_source, landings, latest, contracts}`,
with `landings` its landings (the `capture_landed` events of `--section
activity`), `latest` its most recent landing (`landed_at`, the `run` and
`line` that landed it, the Capture's `capture` handle and `Capture:` `ref`,
its `observed_at` and `size`, and the Capture card's `status` and `erased`)
and `contracts` each CaptureContract version they were landed under, with its
count. Internal landing-index projection attributes each fresh landing to its
`logical_source` once; when serving a page for a restricted CaptureContract
(`body_access: restricted`), a caller without `cruxible_body_read_restricted`
(`GOVERNED_WRITE`) does not open the Capture envelope to populate `latest`:
`latest.observed_at`, `latest.size`, `latest.status_detail`, and `latest.erased`
are omitted, `latest.status` reflects landing presence alone (matching an
uncited restricted Capture card), and no Capture body bytes are ever read or
returned here. Like `--section activity`, it is operational state read live at the
current head whatever `--at` names. Each landing is indexed once, with
running tallies per source, so a page costs its sources, never their
landings. Landing records are best-effort: `sources_unattributed` counts the
landings whose record or Capture envelope could not be read, so no source is
known, and a latest landing that can no longer be read is marked
`unavailable`. A Capture naming no logical source (a Procedure's emitted
output) belongs to no row.
`--section graph` pages the Subject graph for a whole-graph view: first the
live Subjects (`graph.nodes`, each `{subject, kind}` with `subject` the
`kind/id` ref `get` reads, by kind then Subject), then the live Claims whose
object is a Subject (`graph.edges`, each `{claim, source, predicate,
qualifier, target}`, by target then Claim). `graph.totals.subjects` counts the
live Subjects on every page, from the counters the projection maintains. A
page reads only its own rows through two projection indexes, so loading the
whole graph costs its Subjects plus its Subject-valued Claims; every page reads
at the first page's coordinate. Edges carry no contested status, and there is
no edge total: neither is kept in those tables.
`--section pins` lists the required pins of live definitions (capabilities,
CaptureContracts, ClaimTypes, Contracts, Lines, Procedures, mandates,
Providers, queries, ResolutionContracts, SubjectKinds and Triggers), each `{source, role, target, target_digest,
current}` by source then pin order, `current` false when the pin names an
earlier version of its target. Read by target, the rows say who uses a
definition: the Procedures that capture under a contract (role
`capture-contract`), the Lines on a Procedure, the mandates that settle a
ClaimType. A page reads only definition rows (never a Claim's or a Subject's
pins), so the whole listing costs the ontology, not the instance.
`--section capabilities` lists the capabilities this instance holds, each
with its effect, request and result Contracts and description (`get
Capability:NAME@N` reads one); `--section operations` lists the provider
operations a Line can bind a slot to, each with its own Contracts, effect,
refusals and the capabilities it serves (`get Provider:NAME` reads a build);
`--section contracts` lists the Contracts. `--section
principals` lists the principal registry (`get Principal:ID` reads one), and
`--section policies` every live standalone or embedded governed policy with its
declaring artifact (`get ApprovalPolicy:instance` reads the approval policy,
and `get ProcedureRuntimePolicy:instance` the Procedure runtime ceilings).
The default map also counts every accepted Claim by status (accepted,
conflicted, ineligible, overturned, retired) under `artifacts.claims`. Kinds page the same way
when there are more than `--limit`. `--at` reads an earlier accepted generation.
`--json` returns the whole structured answer, including the coordinate and
generation.

`cruxible get Provider:NAME` opens the newest live build listed by `provider list`;
`Provider:NAME/BUILD` or its artifact path opens that exact build, including a
retired build. Tied newest registrations refuse with their build references and
a `provider list` repair. Provider reads support `summary`, `history` and `proof`.

When the current Git worktree holds this instance's floor (see
[floor](#floor)), orient also reports
`floor: {at, generations_behind}`: the accepted Git OID the floor was exported
at, and how many accepted generations it is behind this answer (`null` for a
floor exported before generations were stamped). The text output prints
`Floor: .cruxible/floor at <oid>, N generation(s) behind; refresh: cruxible
floor export --force`. It reads only the floor's `manifest.json` (its
coordinate and generation); it never re-exports.

When the workspace holds a vocabulary file (see [vocabulary](#vocabulary)),
orient also reports `vocabulary_file: {at, state, definitions_behind}`: the
Git OID its header was exported at, and how many ClaimTypes and SubjectKinds
were accepted since (`state` is `current`, `behind`, or `invalid` for a header
that cannot be read or names an export this instance does not hold). The client
sends only the header's Git OID; the daemon counts the definition changes since
that generation (one ranged read of the change records, never the vocabulary).

## vocabulary

~~~text
cruxible vocabulary export [--force] [--json]
cruxible vocabulary plan [FILE] [--json]
cruxible vocabulary apply [FILE] [--rationale TEXT] [--no-accept] [--json]
~~~

The vocabulary file, `.cruxible/vocabulary.yaml`, states every kind and its
fields (ClaimTypes) in one YAML file, committed beside `files.yaml`. It is an
authoring input, never the authority: the signed ledger stays the record.

`export` writes it from the accepted vocabulary at the head, and is its only
writer. A field states what differs from the defaults
(`cruxible write --schema` shows them), in shorthand
where shorthand says the same thing and in the full ClaimType input form
otherwise (evidence rules, multi-kind predicates); every entry is checked by
lowering it back to the accepted digest, and export refuses rather than write
one that would change what it means. Its header, `based_on`, records the
accepted coordinate it was read at and a digest of that vocabulary. Export
replaces an existing file only when nothing in it would be lost: the file
parses and, planned against accepted state, states no change of its own (an
edit already applied, or a definition someone else changed since the file's
export and the file restates unedited, is not lost; definitions it leaves out
never count; a retirement counts as applied only once the head no longer
holds the definition). Otherwise it refuses, naming the pending changes;
`--force` replaces it. A file whose header does not match the export it names
is kept too: restore the header, or `--force` replaces it with accepted
state. Git is not consulted, so edit, apply, export works in any folder.
A kit-owned kind or field carries a `# kit: <id>` comment.

~~~yaml
kinds:
  dev.item:
    description: A planned piece of work.
    fields:
      slug:
        key: true
        value: 'string{pattern: "^[a-z0-9-]+$", max_len: 80}'
      state:
        enum: {open: Not done., done: Done., wontfix: {becomes: done}}
      blocks: {link: dev.item, many: true}
      title: {retired: true}
~~~

A field takes these shorthands beside any ClaimType input field: `enum`
(members as a list, or `{member: meaning}`), `link` (a Subject-valued field:
`link: KIND` or a list of kinds), `many: true`, `key: true` (a key of the kind,
in file order) and `retired: true` (with an optional `reason`). A kind states
its SubjectKind with `description`, `minted: true`, `keys` (the full form, when
its keys are not its own fields), `uniqueness`, `normalizers` and
`retired: true`; a kind with only `fields` changes no SubjectKind. The loader
is strict: a duplicate key, an unknown key, an alias or merge key, an empty
value, a decimal number, a date or a `yes`/`no` boolean refuses with its line.

What the file leaves out is untouched: a kind or field it does not name is
listed by `plan` as left as it is, never retired, and a property an existing
field's entry leaves out keeps its accepted value (`null` clears one that may
be empty). Only `retired: true` retires; the field's live Claims retire with
it.

`plan` reads the vocabulary at the export the file names, diffs the file
against it, and lists each definition added, replaced (with the properties
that change) or retired, `kit=<id>` on kit-owned ones, then the daemon's
write-free preflight and lint (a read-only caller sees the plan without it).
It writes nothing. An enum member written `{becomes: other}` leaves the enum
and each of its live Claims is said again with `other`, keeping its identity,
Subject and role and citing its own Capture again; `{retire: <reason>}` retires
them instead. `plan` lists those Claims first.

`apply` submits the same members as one ordinary change set, landing when the
approval policy and the caller allow (`--no-accept` keeps the proposal). An
edited field's successor pins the digest the export read, so a field someone
changed since then refuses at preflight
(`cruxible.authoring.claim_type_succession_invalid`, naming the member); a
SubjectKind changed since then refuses before submitting. Re-export, merge the
edits, and apply again. After it lands, `vocabulary export` moves the file's
baseline to the new head; `next` names a file behind accepted state as
`vocabulary_file_behind` and a header naming an unknown export as
`vocabulary_file_baseline_invalid`, repaired by `vocabulary export` and by
`vocabulary export --force` (or restoring the header) respectively.

## stub

~~~text
cruxible stub [--out PATH]
~~~

Writes a compact runnable `schema.py` Python module typing this instance's accepted
vocabulary -- plain `Subject` subclasses, `*Patch` `TypedDict`s for partial `tx.update`
calls, and `*Row` `TypedDict`s for pipeline reducers, covering each Subject kind,
predicate, and enum literal (distinct from the low-level World `.pyi` stub used with
`cx.world()`). Kinds are typed at the schema level, never one attribute per Subject,
so the generated module depends on the vocabulary alone: it does not grow with the
data and changes only when a SubjectKind or ClaimType does. Without `--out` the
module source goes to standard output.

The stub names in a header comment the digest of the vocabulary it types, and
is byte-identical for that vocabulary, so a regenerated stub shows the
vocabulary movement as an ordinary diff. It carries no authority: the SDK still
refuses a world whose orientation has moved.

The workspace keeps one at `.cruxible/schema.py`, beside the floor. `cruxible
init` and `workspace attach` write it the first time; with floor delivery on,
the daemon keeps it current as part of each floor refresh, re-rendering it only
when an accepted generation changed the vocabulary (it reads only the change
records since the generation it last checked, and writes the file only when its
bytes differ). With delivery off, `cruxible stub --out .cruxible/schema.py` is
the refresh. `cruxible python --check` keeps its own per-instance copy and needs
neither.

## python

~~~text
cruxible python SCRIPT [ARGS]...
cruxible python -c CODE [ARGS]...
cruxible python - [ARGS]...
cruxible python --check SCRIPT... | -c CODE | -
~~~

Runs a script with the interpreter the CLI itself runs on, so `import
cruxible_client` is the SDK installed with this `cruxible`, from any repository
or worktree and with nothing installed into that project's environment.
`-c CODE` runs a string and `-` reads the script from standard input, as
`python` does (`cruxible python - <<'PY'` takes a heredoc); options for the
script go after SCRIPT, and the exit status is the script's. It is how an agent
in any repository (Go, Rust, TypeScript, or Python with an unrelated virtual
environment) uses the typed SDK, the primary authoring surface whenever it can
run code, with `.cruxible/schema.py` typing the vocabulary.

The connection this command resolved reaches the script through its
environment: the daemon (`--server-url` / `--server-socket`, as
`CRUXIBLE_SERVER_URL` or `CRUXIBLE_SERVER_SOCKET`, exactly one), the instance
(`--instance-id`, as `CRUXIBLE_INSTANCE_ID`), the acting principal with its key
and credential, and whatever `--env-file` / `CRUXIBLE_ENV_FILE` loaded (already
applied with explicit flags kept, so the child does not read the file again).
`Cruxible.connect()` in the script picks them up; nothing is printed or put on
a command line.

~~~bash
cruxible --env-file ~/keys/reviewer/cruxible.env python triage.py --limit 20
~~~

`--check` type-checks instead of running, with pyright, against this
instance's schema stub. No pyright configuration is needed: the stub is put on
the checker's path as the module `schema`, the way `cruxible stub` documents
importing it.

~~~python
from cruxible_client import Cruxible
from schema import WorkItem

with Cruxible.connect() as cx:
    item = cx.get(WorkItem, "wi-1")
~~~

A misspelled kind, field or enum member prints one line per diagnostic
(`FILE:LINE:COL: error: ...`), then `check: N error(s), files: N`, and exits 1;
a clean check prints `check: ok` and exits 0. The first line names the stub used
and whether it was `reused`, `revalidated` or `rendered`. pyright is found on
`PATH` or beside the CLI's interpreter; without it the check refuses with
`cruxible.python.pyright_unavailable` (repair: `uv tool install pyright`).

The stub is cached per instance in the per-user Cruxible directory (beside the
CLI context file: `~/.cruxible/stubs/<instance>/schema.py`, or beside
`CRUXIBLE_CLI_CONTEXT_PATH`), so every checkout and worktree shares one. Each
check reads the accepted head; an unchanged head reuses the stub with no other
read, a moved head re-reads only the vocabulary listing, and the stub is
rendered again only when a ClaimType or SubjectKind changed (or the cache names
another daemon endpoint). `cruxible stub --out PATH` is unchanged.

## since

~~~text
cruxible since GENERATION [--limit N] [--max-bytes N]
  [--access-profile FILE|-] [--cursor FILE|-] [--json]
~~~

Returns signed accepted ChangeSet members in `(GENERATION, pinned head]` order.
`--limit` (default 100, at most 1000; `--max-rows` is the same option and the
wire field `max_rows`) bounds the rows on a page. A truncated page ends with
`More: cruxible since ...`, the command that continues it.
The text output prints one line per value, led by the generation and the
action: `28  create  catalog.part/bp-1142  semantic.alias = bp1142  [CLM-…]`,
and `retire subject KIND/ID` for a retired Subject.
Follow `next_cursor` to continue against the same historical head even if main
advances; the cursor binds the lower bound, access profile, and page budgets.
A page reads only the generations it shows, starting where the cursor stopped,
never the accepted history before it. `orient --section generations` lists the
generations themselves.

## floor

~~~text
cruxible floor export [--force] [--with-discovery] [--json]
cruxible floor delivery STATE [--instance-id ID] [--json]
~~~

The floor has one writer. A local daemon with a registered workspace and
delivery on writes it after every accepted generation (the `floor-refresh`
Trigger), together with the schema stub `.cruxible/schema.py` when that
generation changed the vocabulary (see [stub](#stub)), and `floor export` over its socket only asks it to deliver now; over
TCP the export refuses, naming `floor delivery off` as the way to write from the
client. Everywhere else `floor export` is the pull. `floor delivery` (local
socket only) chooses between the two.

Writes the deterministic greppable floor of accepted state to the fixed derived
cache `.cruxible/floor/` under the current workspace. The floor is the
grep-first front door to accepted state: agents search it with grep and read
the file a hit lands in. It does no matching of its own. The read and write
verbs (`get`, `query`, `orient`, `set`, `retire`, `write`) confirm live
verdicts and act.

### The loop

1. **Grep.** `grep -rn "some text" .cruxible/floor/current`.
2. **Read the header.** Every `current/` file starts with one line naming its
   ref and the generation it last changed, for example
   `# project.task/ship-v1  kind=project.task  changed gen 412`.
3. **Get the ref for live verdicts.** `cruxible get project.task/ship-v1`.
   The floor shows accepted values and no verdicts; `orient` says how many
   generations behind the head the floor is.
4. **Write with the verbs.** `cruxible set project.task/ship-v1
   status done --because "…"`.

An agent without a shell searches the values with
`cruxible query --contains "some text"` (`cruxible_query`
with `contains` on MCP) instead.

### What is in the floor

The floor is a pure function of the accepted coordinate (a change's rationale
is its accepting admission's, the one `get` shows). It holds no source content:
Document and evidence bodies stay behind `get`, and the ledger clone is the
audit path.

| Path | What it holds |
|---|---|
| `current/<kind>/<id>.yaml` | One file per Subject, values first (below). |
| `current/<kind>/<id>.<field>.txt` | A text value too long to inline (over 2 KiB or 40 lines), whole; never truncated. |
| `current/<kind>/INDEX` | One tab-separated line per Subject of the kind: ref, a title-like value, `field=value` for each state-like field. |
| `ontology/INDEX` | One tab-separated line per kind a live SubjectKind or ClaimType names: kind, identity rule, field count, owner, the description's first sentence. |
| `ontology/kinds/<kind>.yaml` | One card per kind (below), in the `current/` convention: identity, then an entry per live field under `fields:`, and the fields of other kinds pointing here. |
| `ontology/claim-types/INDEX` | One line per live ClaimType: predicate, subject kinds, value type, cardinality, default role, evidence (contracts and requirement), `stale_after`, contention, owner. |
| `ontology/contracts/INDEX`, `ontology/contracts/<name>.yaml` (the contract's public name, such as `cruxible.foreign-source.catalog.yaml`) | One line per live CaptureContract (grade, source kinds, logical sources, evidence kinds, how many live ClaimTypes admit and require it, owner), and a card naming those ClaimTypes. |
| `ontology/queries/INDEX` | One line per live QueryDefinition: name, parameters (`name:type`, `?` optional), result shape and cardinality, description, owner. |
| `ontology/lines/INDEX` | One line per live Line: Procedure, `max_authority`, the trigger input and event it accepts, the live Triggers aimed at it, and the live Mandates on its Procedure (grant, validity window, `suspended`). Enablement is operational: `orient --section lines`. |
| `ontology/kits/INDEX` | One line per installed kit, from its receipt: version, owned prefixes, the generation it was installed and last changed, live owned definitions, kept divergences, definitions edited locally (`(retired)`, `(missing)` marked), owned definitions retired, bundled providers. Whether a newer release exists is not accepted state: `cruxible kit status`. |
| `changes/INDEX` | Newest-first bounded index of the last 25 accepted generations, one tab-separated line each: generation, timestamp, actor, human-readable touched refs (`kind/id#field` and definition refs, bounded to 5 plus `(+k more)`), and rationale. |
| `changes/<seq>.json` | The accepted change that introduced a current Claim revision or a current live definition revision: time, actor, the rationale of the admission that accepted it (the one `get` shows), and the refs it changed. |
| `sources/INDEX` | Written by the client from `sources/LEDGER` and its own file catalog, outside the daemon manifest: one tab-separated line per evidence source (self-source Captures excluded; a Document is a source, cited or not, on the line of its name): source, CaptureContract(s), where it lives (the workspace path the catalog binds it to, `(missing)` when that file is gone; otherwise the ledger locator), citing-Claim count, the generation it last changed. |
| `sources/LEDGER` | The same lines from accepted state alone, which holds no workspace paths: the locator is the Document of the source's name (`Document:<id>`); otherwise every distinct `coordinate/selector` type pair its Captures were taken at, sorted and comma-separated (a foreign source has none); or `-`. |
| `projections/INDEX` | Written by the client from its own workspace bindings, outside the daemon manifest: one line per workspace file bound to accepted state (Document body, evidence source, rendered block), its role, bound ref and the generation that ref last changed. A bound file that does not exist is a `workspace_binding_missing` row in `next`, not a line here. |
| `manifest.json` | Compact root header (< 1 KB): the coordinate, its generation, the renderer, `file_count`, `notes_digest`, `checksums_digest`, and `floor_digest`. |
| `checksums.json` | The byte-sorted per-file SHA-256 inventory and each file's `changed_at` generation, bound by `checksums_digest` and `floor_digest` in `manifest.json`. |
| `subjects/`, `claim-types/`, `procedures/`, `coverage-manifest.json` | Only with `--with-discovery`: the discovery cards other tools read (they carry digests and addresses) and the export's coverage boundary. They need the whole accepted facts read, so they cost most of an export. |
| `README.md` | This loop, for an agent that lands in the floor cold. |

A `current/` file is a strict subset of YAML, so it both greps line by line and
parses with any YAML reader:

~~~yaml
# project.work_item/item-1  kind=project.work_item  changed gen 5
governs:
  - project.work_item/item-2  # CLM-985cd53c0dc20d4eb15481d8980bf35c
  - project.work_item/item-3  # CLM-b5d5f511045eb94131d21f2a59595484
measured: 3  # CLM-714a14a1891fef7eb464b69de3a4e2c6
ruling: |  # CLM-ca6f1cf4aa8db970935fe9792c07b509
  Rulings are text.
  Every line of this one greps on its own.
status: ready  # CLM-ee98966ed497f1b629f44bf4eb686cb5
title: "Tidy the CLI: part #1"  # CLM-77795e37bc864490c35f2c603f2a12d6
incoming:
  - governs <- project.work_item/item-4  # CLM-0f3a…
~~~

- Fields use the same short names `orient` advertises and `query` resolves.
  Every live Claim of a slot is shown: a many-valued field, or a single-valued
  one with several live Claims, lists every value.
- Each value ends with the Claim that states it (`CLM-…`); `get` on it lists the
  Captures behind it. A Subject-valued field shows the other Subject's ref.
- `incoming:` lists the live Subject-valued Claims of other Subjects that point
  here, as `<field> <- <ref>`, so either end of an edge greps.
- `flags:` carries only the structural `contested`: a single-valued field with
  more than one distinct live value. No verdict (stale, uncovered,
  contradicted) is in the floor: verdicts move with time and evidence, which no
  coordinate fixes.
- Prose lives in Documents. The floor lists their sources without copying their bodies.

An `ontology/` file shows live definitions only, with no Subject or Claim
counts (they move with every write; `orient` has them). Each file's first line
names it, its owner and `changed gen <n>`. `owner=` is `kit=<id>` (an
installed kit's receipt owns the definition), `kit=<id> edited` (and the held
definition's content differs from what the kit installed), or `local` (no
receipt owns it; a kit's carried definitions are pinned, not owned). The kind
and contract cards follow the `current/` convention: a `#` header line, then a
strict subset of YAML that both greps line by line and parses. A kind card:

~~~yaml
# vulnerability  ontology  owner=kit=security  changed gen 812
kind: vulnerability
identity: "keys: security.vulnerability.cve_id (unique)"  # SubjectKind:vulnerability
description: A publicly disclosed software weakness tracked by CVE id.
fields:
  kev_listed:  # boolean  one  roles decision|observation (default observation)  evidence cisa.kev (captured)  contention only_contender/unresolved
    predicate: security.vulnerability.kev_listed
    owner: kit=security edited
    type: boolean
    cardinality: one
    roles:
      - decision
      - observation
    default_role: observation
    evidence:
      - cisa.kev
    evidence_requirement: captured
    contention: only_contender/unresolved
    settled_by:
      - "mandate kev-auto  Procedure:kev-sync  settle create|revise  condition query:kev-confirmed  valid 2026-10-01T00:00:00Z..2027-01-01T00:00:00Z"
    description: Listed in CISA's Known Exploited Vulnerabilities catalog.
pointed_at_by:
  - "affected_by <- package  security.package.affected_by  many"
~~~

Each field's key line carries its signature as a comment, so a grep for
`<field>:` lands on a line that describes it. `settled_by` lists each live
settle Mandate whose scope pins the ClaimType, or `review`.

### Freshness and deltas

Every file is stamped with `changed_at`, the latest accepted generation that
touched any of its inputs (for a `current/` file: the Subject, its Claims of
any lifecycle, the Claims pointing at it, and what the ClaimTypes naming its
fields show of them, their cardinality and liveness; for an `ontology/` file:
every definition that ever showed on it, and the kit receipts and Mandates
annotating those). A file's bytes differ between two generations exactly when its stamp
moved, so a floor at generation B lacks exactly the files stamped after B plus
the paths dropped since. `orient` reports `floor: {at, generations_behind}`
from the manifest alone.

A change's rationale is the one `get` shows for it (`--detail evidence`, and
each revision's `reason` under `--detail history`): the exact admission that
accepted the change's candidate, by its own actor and never withdrawn; with
none or several, the change shows none. The manifest binds every rationale
`changes/` shows (`notes_digest`).

The daemon keeps a rebuildable floor index on each instance and advances it by
the ledger diff: a generation restamps and re-renders only the files its
changed paths reach, and each file is hashed once, when it is rendered.
`floor export` and every refresh send the generation and renderer of the floor
the workspace holds to `POST /{instance}/floor/delta`, which answers with a
delta (or the whole floor, for a missing, newer or foreign base). One shared
apply verifies the base and head manifest digests and the bytes actually
installed before writing anything (a hand-edited, missing or stray file makes
it ask for the whole floor, which repairs it while keeping the client's own
`projections/INDEX` and `sources/INDEX`), writes each file atomically through
directory descriptors that never follow a link, and writes `manifest.json`
last, so an interrupted refresh resumes cleanly. A file is proven by its stat
and re-read only when it changed after the floor was last verified, and a
directory is listed only when its entries did, so a refresh costs a stat per
floor file rather than a read. The two INDEX files are rewritten only when
their bytes change.

### Writing the directory

The daemon returns bytes keyed by floor path and never writes a client path;
export refuses a non-empty directory that holds no floor unless `--force` is
given, and a floor already at the head is a no-op success reported as
`unchanged`. With `--with-discovery` the export is a full export and also
carries its coverage boundary in `coverage-manifest.json`. `floor_output.path`
is obsolete and refused; a v2 coverage config enables refresh with only the
fixed profile. `floor export` records that profile, and its opt-in parts, so a
refresh after an activation exports the same parts and the following `next`
observation no longer reports the floor as `missing` after a successful export:

~~~json
{
  "tag": "playbill-coverage-workspace-config-v2",
  "floor_output": {
    "tag": "playbill-floor-output-v1",
    "format": "playbill-floor-export-v7",
    "include": ["discovery"]
  }
}
~~~

`include` is present only for a floor exported `--with-discovery`. A profile
recorded at an older floor format (v2, v5 or v6) is still read and refreshes to
the current format; any other format or tag is refused until `floor export
--force` rewrites it. `manifest.json` and `checksums.json` bind and digest the
exact rendered bytes, so repeated exports at one accepted coordinate remain
byte-identical.

## coverage

~~~text
cruxible coverage resolve
  [--bind PATH=PLANE:IDENTITY]... [--bindings FILE|-] [--root DIR]
  [--file PATH]... [--range PATH:START-END]...
  [--grep-results FILE|-] [--all] [--view cards|manifest] [--brief] [--json]
~~~

resolve answers what the working files you just read or changed have to do with
accepted state. Every working path is bound to a logical source by a
declaration, never inferred from a filename, because identical bytes in another
file are precisely not the same source. The declaration is the workspace's
file catalog (`.cruxible/files.yaml`): each catalogued file binds to
`external:<name>`, the identity file evidence is cited under. `--bind` and
`--bindings` (a mapping, `-` for stdin) override it path by path, for example to
bind a file to a ledger path. The CLI reads and hashes the bytes locally; the
daemon reads no client filesystem.

Governed spans are annotated inline in card order. Ungoverned results are
summarized once per operation, never one line per result:

~~~text
exact  catalogs/acme-2026.md:4-4  catalog.part/bp-2210  fits = catalog.vehicle/honda-civic-2019  [CLM-ef7f11e28462]
Cruxible coverage: spans 1 exact, 0 drifted, 0 candidates, 0 none; cards 1 exact, 0 drifted, 0 candidates
coverage complete for 1 returned spans at generation sha256:...
omitted cards: 0, truncated spans: 0
~~~

Each governed span leads with `subject  field = value  [CLM-…]`; the full
binding of each span is in `--view manifest` and `--json`.

A `none` is factual only inside a complete boundary, so a span whose health is
`partial`, `stale`, `denied`, or `unavailable` prints that health and its reason
codes rather than reading as an absence.

If a span mixes an exact citation with an indistinguishable repeated cited
window, resolution refuses with `cruxible.coverage.occurrence_ambiguous`
(HTTP 409). Its candidates and repair name the duplicate byte ranges. Make
the cited text distinguishable at those occurrences before resolving again.
An ambiguity-only span remains a candidate answer with no occurrence bound.

`--all --view manifest` renders the coverage manifest over every bound file:
epoch, health, completeness, and the sources a `none` would have been factual
inside.

Resolving coverage changes no accepted state. It writes the local coverage
manifest cache, and appends a consumption receipt when the daemon runs with
`CRUXIBLE_CONSUMPTION_RECEIPTS=on`.

`.cruxible/coverage.json` holds the workspace's instance, transport and floor
profile only; it carries no path rules. A harness that owns its tool executor embeds the vendor-neutral
middleware in `cruxible_core.coverage.middleware` and passes its own rules.

## proposal

~~~text
cruxible proposal list [--status open|awaiting_readmit|settled|incomplete] [--limit N]
  [--cursor CURSOR] [--json]
cruxible proposal readmit PROPOSAL_ID [--dry-run|--commit] [--at OID] [--json]
cruxible proposal withdraw PROPOSAL_ID --reason TEXT [--dry-run|--commit] [--at OID] [--json]
cruxible proposal reject PROPOSAL_ID --reason TEXT [--dry-run|--commit] [--at OID] [--json]
cruxible proposal review PROPOSAL_ID [--detail] [--evidence-only] [--include-body|--redacted]
  [--changes-from N] [--definitions-from N]
  [--summary-after CURSOR] [--summary-group GROUP] [--rows-after CURSOR]
  [--rows-limit N] [--groups-limit N] [--findings-after CURSOR]
  [--workspace-root DIR] [--item-reasons-after CURSOR] [--item-reasons-limit N] [--json]
cruxible proposal approve PROPOSAL_ID
  [--signer-id ID] [--key FILE] [--yes] [--hold] [--full] [--json]
cruxible proposal activate PROPOSAL_ID [--brief] [--json]
cruxible get PROPOSAL_ID [--detail proof]
~~~

`get` is the one proposal read. Its card names the status, verdict, actor,
rationale, originating Line and exact digest (when run from a Line), and changes; a refused proposal's card carries every refusal
diagnostic with its code, message and repair, and `--detail proof` adds the
admission, evaluation and candidate records. A rejected or withdrawn
proposal's card adds `closed_by` (the reviewer who rejected it, or the author
who withdrew it), `closed_at` and `closed_reason` (the `--reason` text,
whole); `proposal list` prints the same under the row as `rejected by WHO at
WHEN: REASON`, the reason cut at 200 characters. `get` also takes a proposal
id without `sha256:`, whole or as a unique prefix of at least 8 hex characters
(bare or after `Proposal:`), when no artifact has that name.

`cruxible whoami` names the actor and where its ID came from (the
credential's principal, the configured principal ID, or the local operator),
whether a credential authenticates it (with auth off the ID is a claim, not
authentication), its effective permission mode, accepted principal-registration
status, and current coordinate. It also says whether this actor can author and,
if not, why: `can_author` and `authoring_refusal` carry exactly the code, detail
and repair authoring would return (`cruxible.identity.principal_unconfigured`,
`principal_absent`, `principal_revoked`, `credential_unbound`,
`permission_insufficient`, or `cruxible.instance.decommissioned`). Authoring
refuses such an actor at `cruxible write` (dry-run and submit), before any payload is lowered or
preflighted, rather than at proposal evaluation
(`cruxible.proposal.creator_principal_invalid`).
`proposal list` prints a labeled `COORDINATE_TIME` column and deterministically
separates current open candidates from accepted, refused, and stale terminal
evidence so retries do not depend on remembered IDs. `--status
awaiting_readmit` lists the stale ones: their base moved, so each waits for its
author's `proposal readmit`. It returns one page
(default 50, at most 500); a cut page has `truncated: true` and a `next_cursor`
for `--cursor`, which keeps reading the first page's accepted coordinate. A
proposal admitted or withdrawn between pages changes the listing, and the
cursor is then refused as `cruxible.list.cursor_stale`: list again without it. Proposal actions accept a
full digest, a unique digest prefix (`sha256:` plus at least 8 hex characters),
or a target ref whose current Git target
names exactly one admission; unknown and historical ambiguous selectors are
typed refusals that point back to `proposal list`.
A proposal behind the head is stale only when the head changed what it touches
since its base (`stale_paths`, above). A path the head now holds exactly as the
proposal proposes it is no conflict: two pending writes that cite the same new
file each carry its CaptureContract, and the second stays open when the first
lands. Overlapping changes require the author's explicit `proposal readmit`.
The daemon verifies the original signature before an approval can supersede
its source. When recompilation changes members, the successor needs fresh
review even if its policy requires no signatures. For an unchanged set,
`proposal approve` and `proposal activate` can land it at the head. Its bytes are
readmitted there under its author (the admission's `readmits` link names the
source, proposed at its base, and the head it landed at), the source closes as
superseded, and the result is the typed `cruxible-proposal-recompiled-v1` with
`members_identical: true`. Before landing a non-stale change, activation
counts approvals. An unapproved
proposal refuses `cruxible.approval.requirement_unsatisfied` (naming the
eligible signers, repair `proposal approve`) before anything is landed,
readmitted or withdrawn, whether its base moved or not. An approval signs
exactly one candidate, and the landed one is a new candidate with a new
digest. `proposal approve` with no reviewed digest (CLI and MCP) signs the
landed candidate in the same command when its members are identical. Bound to
the candidate that was reviewed (`--candidate-digest DIGEST` on the CLI,
`candidate_digest` on MCP, always on the SDK's `approve(reviewed=...)`), it
refuses `cruxible.approval.reviewed_candidate_changed` instead: the refusal
names the landed proposal and its candidate, says `members identical: true` or
`false`, signs nothing, and its repair is `proposal review NEW`. The approval
and activation receipts name the source in `readmits`, and the CLI prints
`Landed at the head as NEW: the same change set (proposed as SOURCE)` and
`Approved CANDIDATE (PROPOSAL) as SIGNER`; approving a proposal that is itself
a readmission prints `NEW replaces SOURCE (readmitted at the head); act on
NEW`. The source closes with terminal reason `superseded`: `proposal list`
prints `superseded_by: NEW` under its row, and `get SOURCE` shows
`superseded_by` and `closed_by`, the principal whose approval, activation or
readmit landed it (often not its author, who is `actor`). Acting on the source
afterwards refuses as superseded, naming the proposal that replaced it, with
the repair `cruxible proposal activate NEW`. Approving, activating or
approve-submitting a proposal that is already accepted refuses
`cruxible.proposal.already_accepted`, naming the accepted git oid and
generation (repair `cruxible get`), and stores nothing; so do withdrawing and
rejecting one.

A signer registered after a proposal's base is absent at that base, where its
signature would be checked. `proposal approve` by such a signer, active at the
head, first lands the proposal at the head as above (the CLI says `Landed at
the head as NEW ... before SIGNER was registered`) and signs the landed
candidate; the signer's eligibility is checked first, so a refused signer
changes nothing. Only a caller who may submit approvals triggers the landing;
any other refuses `cruxible.approval.signer_after_base` with the author's
`proposal readmit` as the repair. An approval bound to the reviewed candidate
(`--candidate-digest`, MCP `candidate_digest`, the SDK) lands it and refuses
`cruxible.approval.reviewed_candidate_changed`, naming the landed proposal to
review; so does an unbound one when the landed members differ from the
source's, since nothing with changed members is signed unreviewed.
A change set the author's readmit would recompile (retained authoring input,
including one holding a ClaimType) lands at the head the same way for such a
signer. A kit change or a generated ClaimType migration does not: it was
planned against the instance at its base, so the approval refuses
`cruxible.proposal.readmit_requires_resubmission`, naming its author and the
command that remakes it at the head (`kit add` or `kit remove` committed
again, or `claim-type migrate`), and publishes nothing. A Line's or Procedure's
proposal re-decides at the head instead, as below. Approving a stale proposal
refuses `cruxible.proposal.stale` (reason `changed_since_base`, naming the
paths): only its author's readmit answers it.
`proposal activate` recompiles a stale authoring/write or
Procedure proposal from its retained input at the current head, without running
providers. The fresh proposal supersedes the stale one. Activation lands it
in the same call when no approval is required; otherwise the typed
`cruxible-proposal-recompiled-v1` result names its new ID and whether its own
member bytes are identical. `changed_members` lists up to 50 paths in sorted order,
each marked `added`, `replaced`, or `removed`; `changed_members_truncated` marks
a longer list. Text output ends with `Next: cruxible proposal review <new-id>`
for a pending review, or `Next: cruxible proposal activate <new-id>` when ready.
Review that new proposal normally: approvals are
never carried or signed for it. A lowering or pin refusal leaves the source
stale with `cruxible.proposal.stale` and `context.recompile_reason`; repair by
readmitting, withdrawing, or submitting corrected input. Exact-byte origins
(such as kit add and provider move) keep their existing stale behavior.
If an exact-byte proposal loses the publication compare-and-swap, activation
recovers the winner and returns its `lost_cas` receipt without recompiling or retrying.

`proposal approve` signs the reviewed candidate. At a terminal it prints the
first page of `proposal review` (its paging hints name the full `proposal
review` command), then the approvals still required, and asks first; `--yes`
signs without asking and prints one counts line plus any earlier refusals
(`--full` renders every member). Without
a terminal to prompt at (an agent, a script, CI) it refuses before calling the
daemon unless `--yes` is passed, with the repair to review first and then
approve with `--yes`. Like every proposal act it needs a named principal:
with none it refuses as the daemon answers (`cruxible.identity.principal_unconfigured`,
or `cruxible.identity.credential_unbound` for an unbound credential), adding
that `--principal-id ID --key FILE` signs as that principal. When that signature completes
the candidate's required approvals and your tier may activate (`graph_write`),
the same command activates it and reports both: the JSON receipt carries
`activation`, the activation receipt. `--hold` signs only, for a reviewer
leaving activation timing to someone else. Otherwise the receipt's
`not_activated` says why: `approvals_remaining` (with the count in
`approvals_remaining`), `held`, `activation_not_permitted`, or `stale` (readmit
it first). While approvals remain, the receipt names whose:
`required_signers` (a signature that must come from a named principal, such as
a principal change's proposer) and `eligible_signers` (who else may sign), and
the CLI prints them (`Awaiting N more approvals (owner must sign; 1 from:
ops2)`) with one `proposal approve` next line per outstanding signer. `proposal activate` remains for a held approval, a candidate that
needs no approval, and activation by someone other than the last signer. The
SDK (`proposal.approve(..., hold=)`), HTTP (`hold` in the approval body) and
MCP (`hold` on `cruxible_proposal_approve` and `_submit`) behave the same.
`proposal readmit` recompiles retained authoring/write and Procedure inputs at
the head; other origins replay their authored bytes. Successful recompilation
links the fresh proposal to its source and records a superseded withdrawal on
the source, preserving its immutable admission and evaluation. It refuses `cruxible.proposal.readmit_already_accepted` when
the change is in accepted state -- the proposal itself was accepted, or its
readmission was (`context.accepted_as`) -- and `cruxible.proposal.readmit_not_stale`
for a proposal on the head or a refused one. Only the proposal's author may
readmit it; anyone else refuses `cruxible.proposal.readmit_not_author` (the
repair is to reject it with a reason). Readmitting an open proposal behind
the head lands it there, as approval would. A stale ClaimType migration is not
byte-rebased because its dependent inventory may have changed; run
`cruxible claim-type migrate` again at the current head instead.

A readmitted proposal that becomes stale can be readmitted again. Recompilation
follows the chain to its retained input. Procedure output and state-tap reads
are retained, write names stay as resolved, and delegated settlement rechecks
its Mandate and condition at the head. Original item reasons remain available
in review and after acceptance.

`proposal withdraw` is the terminal statement for the opposite case: an open (or
stale) proposal that will never be activated, because a hard limit refuses its
activation or its author changed their mind. It writes one immutable withdrawal
record beside the admission, touches no accepted state, leaves every byte of the
candidate readable, and moves the proposal out of `proposal list --status open`
with terminal reason `withdrawn`. Only the actor who submitted a proposal may
withdraw it (a later run of a Line withdraws its Line's open proposal as
superseded, naming the successor in `superseded_by`; see [line](#line)); anyone else
refuses `cruxible.proposal.withdraw_not_author` (the repair is to reject it with a
reason). Withdrawing an already-withdrawn proposal repeats the first answer
rather than rewriting its reason, and a settled proposal refuses, because its
outcome is not an intention to overwrite: an accepted one refuses
`cruxible.proposal.already_accepted` (naming its git oid and generation), as
`proposal reject` does. Authoring the same change again
after a withdrawal makes a new proposal.

`proposal reject` is the reviewer's side of the same ending: a reviewer
(`graph_write`) who will not accept another actor's open or stale proposal
rejects it with a required `--reason`. It writes the same immutable closing
record, marked `rejected`, moves the proposal out of the open inventory with
terminal reason `rejected`, and every settlement door (approve, activate,
readmit) then refuses `cruxible.proposal_rejected` naming who rejected it, when,
and why. The author reads the same in `get PROPOSAL_ID` (`closed_by`,
`closed_at`, `closed_reason`) and under the row in `proposal list`. A proposal's own actor withdraws rather than rejects; rejecting an
already-rejected proposal repeats the first answer, and a withdrawn proposal
cannot also be rejected. The rejection record keeps each Claim the candidate
proposed (`refused_claims`): its statement and the Captures it cites, from
which the match key (content digests of that evidence) is recomputed.

### Earlier refusals of the same statement

When a proposed Claim's statement (subject, predicate, qualifier, object) and
the content of the evidence it cites match a Claim retired earlier, for any
reason, or a Claim of a proposal a reviewer rejected earlier, the proposal
carries a typed receipt of each such decision, exactly as recorded:
`prior_refusals` on each member of `proposal review --json`, and on each child
of a Procedure run's terminal egress. A receipt names the kind
(`claim_retired` or `proposal_rejected`), the prior Claim, the proposal that
retired or proposed it, who decided and when, the recorded reason code (a
retirement's reason; a rejection records none) and rationale, and the
producing Procedure when the Claim names one. "Earlier" means before this
proposal was admitted. `proposal review` lists them, and the `next` rows of an
open proposal count them as `prior_refusal_count`.

Cruxible resurfaces; it does not judge. A receipt never refuses a proposal, never
changes settlement, and is never interpreted: reading it is the reviewer's or
the agent's job. Evidence is compared by content, never by the Capture's own
digest, which also binds the run, the observation time and the contract: each
cited Capture contributes its observed content, the digest of the exact payload
it committed (its evidence commitment digest). A Capture's bytes are its
producer's payload verbatim -- a `workspace.file` read's file bytes, which the
daemon verified against its own source-read receipt; a `web.fetch` Capture's
origin body -- so no operation is decoded to find them. A re-run that
reads identical bytes cites the same evidence; different bytes are a new
question and match nothing. A third-party Provider whose output embeds
run-bound values (a run ID, a timestamp, a request digest) commits different
material on every run, so its Captures do not match across runs. The same
observed content is one piece of evidence everywhere else too: coverage groups
its citations in one row, the floor counts it once, `next` reports new evidence
of it once and treats a Claim that already admits it as having it, and the
freshness-drift detector sees a change only when the content changed. A withdrawal is not a refusal. The
lookup is a keyed index the daemon keeps current as proposals are rejected
(closes of one proposal are serialized, and the index keeps the close that
won) and, for retirements, in post: each read indexes at most one bounded page
of newly accepted generations and the next consumer works through the rest.
While retirements lag, a review, a run result and `next` say how far they are
covered (`prior_refusal_coverage`: indexed through generation G of H; on `next`
in its status, read after the answer's own maintenance, whether or not any row
exists) rather than implying there are no receipts, and settled items are not counted until
the retirements before them are in. It is derived: when it is missing, damaged, or keyed
under an earlier rule, it is rebuilt from accepted history and the rejection
records, and a read that still cannot use it reports no receipts and logs why
rather than failing.

approve signs locally. The private-key path is not sent to the daemon.
Activation is a daemon act and writes nothing locally; it returns the
activation receipt. A workspace the local daemon serves gets its floor from the
daemon's floor-refresh trigger; other setups pull it with `cruxible floor
export`. Read exactly what was accepted with `get` or `query` at the receipt's
coordinate; `next` reports any projection block the change left stale.

### Reviewing a proposal

The ledger is Git, so review is Git. The daemon fetches its own refs into the
attached workspace on every proposal, so a reviewer compares the candidate
against accepted state with standard tooling and no bespoke rendering:

~~~text
git diff cruxible-ledger/accepted...cruxible-ledger/proposals/<proposal-id>
~~~

The daemon's records are notes on that same projected commit, fetched into the
workspace under their own names (`git notes --ref=` prefixes anything that is
not already under `refs/notes/`, so a note parked elsewhere reads back as "no
note found"). From a clone of the ledger mirror, fetch them once:

~~~text
git fetch origin '+refs/notes/*:refs/notes/*'
git notes --ref=refs/notes/cruxible-eval show origin/proposals/<proposal-id>
~~~

The candidate commit carries the change set's own summary as its message: a
subject naming what the set does, then one line per member as `<disposition>
<kind> <address> [qualifier]`. It is prose for a reader; nothing parses it. The
daemon's records travel beside it as Git notes on that commit:
`refs/notes/cruxible-eval` holds the admission and the evaluation verdict with
every diagnostic behind a refusal, and `refs/notes/cruxible-approval` holds the
canonical approval list, each entry carrying its signer's own attestation. Both
are byte-identical projections of the proposal evidence store, which stays the
source of record: activation refuses to settle a candidate whose note disagrees
with it.

A commit shared by several admissions carries one admission/evaluation pair per
proposal, ordered by proposal ID. The approval list retains signatures for each
distinct candidate digest. Match both IDs when inspecting the group. Activation
checks original and materialized advisory aliases; recovery restores valid
incomplete projections without treating modified records as accepted evidence.

`proposal review` prints the reviewer's view by default: the proposal and
candidate digests, the originating Line, `Why:` (the change set's rationale),
the required tier and approvals, findings, counts per Subject kind, then the
value changes and the definitions.

Changing the approval policy or Procedure runtime policy requires ADMIN to
author, readmit, and activate. Review displays `[ADMIN REQUIRED]` for these
changes. An eligible graph-write reviewer can still sign a current candidate.
An administrator must activate it under the approvals required by its parent.

Each value change is printed as `write` prints it (op, Subject, field, value,
Claim and verdict), with its role when not normative. Under it come up to
three citations (`cites CAP-<12 hex> SOURCE#SECTION`, `(own words)` for the
writer's own words) with the cited text, cut at 600 characters. A local working
selection adds `:proposer_asserted` to the review's `origin` label in JSON.
The daemon can verify the retained excerpt's bytes. The proposer attests to
the file origin, which the daemon cannot verify. The underlying citation stays
unchanged. Cited text that is exactly the `Why:` line says so instead of
repeating it. A citation
whose Capture body was erased prints `erased by WHO at WHEN: WHY`; a body
missing or damaged here prints `unavailable`; a reader without body access sees
`cited text withheld`. A Procedure item's own reason prints as `because:`.

Each definition prints its kind, name and action (`created`, `revised`,
`retired`), then its typed fields: a Line's Procedure, authority, bindings
(`slot -> NAME/<12 hex>#operation`), parameters, acquisition, budgets,
inbox and trigger input; a ProcedureMandate's Line, grant, validity,
namespace, Subjects, condition, the kinds it may create, and a table of its
ClaimTypes with the basis for each of create, revise and retire (and value
bounds and binding when any differ); a Runbook's description and steps; a
Trigger's schedule and target. Other kinds print the heading only. A revision
lists each changed field as `changed FIELD: BEFORE -> AFTER`. Names print in
their public spelling (`cruxible.`); `--json` keeps the stored names.

A page holds at most 10 value changes and 20 definitions. `--changes-from N`
and `--definitions-from N` page them from the position the last page printed
(`More values:`, `More definitions:`); a page that cuts the values also prints
counts by Subject kind, field and op. When a proposed Claim cites a Capture
the reader may not read, the summary is withheld: it says so, and each change
keeps its op, Subject and field and each definition its kind, name and action,
without values, verdicts, cited text, reasons or definition fields. The text
is the same from the SDK (`str()` of the summary) and in the `proposal
approve` prompt.

`--json` emits a compact summary by default: counts, `candidate_digest`,
governance requirements, definitions, `change_counts`, and `blast_radius`
summary counts, leaving out the bulky `changes`, `groups`, and `blast_radius`
root/dependent lists unless requested. Pass `--include-changes` (or
`--changes-from N`), `--include-groups` (or `--summary-after` / `--summary-group`),
`--include-blast-radius`, or `--expand changes|groups|blast-radius|all` to expand
the sections you need. `--include-groups` adds the stored fields grouped by kind:
per exact claims-template group (Procedure digest, node and template index),
shared fields once and the varying columns of the first five rows, revisions and
retirements before creations, each row with its before/after values. Large field
values are marked `truncated`; use `--detail --json` for the complete artifacts.
MCP `cruxible_proposal_review` adds the groups with `groups=true` and trims
changes or blast-radius lists with `include_changes=false` /
`include_blast_radius=false`; HTTP keeps full sections by default unless the
request sets `groups: false`, `include_changes: false`, or
`include_blast_radius: false`.

`--summary-after` pages groups; `--summary-group` with `--rows-after` pages rows
of one group. `--rows-limit` and `--groups-limit` default to five and allow at
most ten. `--findings-after` pages findings. Cursors belong to the exact candidate
and group; the response provides each next cursor. Summary pages have fixed
bounds on groups, rows and field bytes. A cold proposal builds a disposable
projection in member batches; subsequent pages use indexed reads.

`--detail` retains the full review, including the Git pointer and note refs;
`--detail --json` returns its complete structured form. A Procedure's detailed
proposal review also prints one page of its items'
reasons, each under the Claim or Subject path it explains (50 by default,
`--item-reasons-limit` up to 500); `--item-reasons-after` with the printed
cursor reads the next page. `proposal approve` shows the reviewer's view before
asking for a signature; `--full` renders every member's artifact and semantic
delta. The signature covers the exact candidate digest.

A reviewer without a workspace attachment clones the ledger mirror instead and
runs the same diff against `origin/main`; see [ledger](#ledger) for what the mirror carries and how to get its URL.

## principal and whoami

~~~text
cruxible principal add PRINCIPAL_ID --key-dir DIR [--signer-key PATH]
  [--mode governed_write] [--kind ordinary] [--name NAME] [--dry-run|--commit] [--at OID] [--json]
cruxible principal add PRINCIPAL_ID --algorithm webauthn-es256-v1 --public-key HEX
  --rp-id HOST --origin ORIGIN --credential-id B64URL [--no-user-verification]
  [--kind ordinary] [--name NAME] [--dry-run|--commit] [--at OID] [--json]
cruxible principal rotate PRINCIPAL_ID --key-dir DIR --name NAME [--dry-run|--commit] [--at OID] [--json]
cruxible principal rotate daemon --name NAME [--dry-run|--commit] [--at OID] [--json]
cruxible principal revoke PRINCIPAL_ID --name NAME [--dry-run|--commit] [--at OID] [--json]
cruxible principal recover PRINCIPAL_ID --key-dir DIR --name NAME [--dry-run|--commit] [--at OID] [--json]
cruxible whoami [--json]
~~~

The principal registry is read with `cruxible orient --section
principals`, one principal with `cruxible get Principal:ID`.
Registration, rotation, revocation, and recovery are governed principal-change
proposals. `principal add` generates the Ed25519 private key exclusively in the
client-held `--key-dir` outside the current workspace and sends only its public
principal record. Every principal-lifecycle proposal requires the PROPOSING
actor's own cryptographic approval before it can settle — the identity shown
by `cruxible whoami`, which coincides with the affected principal only for
self-rotation: run `cruxible proposal approve PID --signer-id <the proposing
actor> --key <that actor's current private key> --yes`, which activates it
once that signature completes it. For `principal add` and `principal recover`,
the signer is the actor performing the operation, never the new or
locked-out principal. `principal rotate` and `principal recover` write the
principal's settings file (`cruxible.env`) beside the new key in `--key-dir`,
carrying the bearer token of the settings file the CLI remembers for it; the
CLI keeps acting with the old file, and the output names the new one to load
once the change is active. Registration neither
grants authority immediately nor sends a private key to the daemon. Other
non-creator principals may record additional voluntary approvals. `--kind`
is explicit and may be `ordinary` or `recovery`; the daemon kind is
instance-owned. Only an active recovery principal may replace another client's
key, including a revoked key. Ordinary principals can rotate their own keys.
An instance created without recovery can enroll its first recovery principal
through a governed registration. Ordinary principals cannot add another
recovery key, replace the configured key or revoke it. Recovery principals
cannot approve ordinary Document candidates.
With `--algorithm webauthn-es256-v1`, `principal add` registers a hardware or
passkey NIST P-256 public key pinned to `--rp-id`, `--origin`, and
`--credential-id` (with user verification required by default unless
`--no-user-verification` is explicitly governed); no private key enters the CLI
or daemon, and approval/credential-mint assertions verify offline against the
governed principal record. New WebAuthn approvals require a low-S P-256
signature in canonical DER. Clients must submit this form. Historical
approvals verify against their original bytes. `principal rotate daemon --name NAME` asks the
daemon to stage a fresh Ed25519 signing key inside managed custody (never
client `--key-dir`) and submit a governed `principals/daemon.json` succession
proposal; once approved and activated, the rotation generation is signed by the
predecessor daemon key and subsequent generations sign with the promoted
successor key while preserving full historical replay from genesis.

`principal add` is the one command that sets up an agent. With `--signer-key`
(your own private key; also `CRUXIBLE_PRINCIPAL_KEY`) it proposes the
registration, approves it as you, and activates it. When the daemon runs with
auth it then mints the new principal's bearer credential at `--mode` (default
`governed_write`), signed with the new principal's key. Everything the agent
needs lands owner-only in `DIR/cruxible.env`: the transport, the instance, its
principal ID, its key path, and, with auth, its credential (written, never
printed). The agent loads it with `set -a; . DIR/cruxible.env; set +a`; the CLI,
SDK and MCP server all read those variables. Without `--signer-key` the
registration is only proposed and the command prints each remaining step:
`proposal approve` (which activates it), and, with auth,
`credential mint --principal-id ID --key-dir DIR`, which writes the token into
the same settings file. `cruxible init` writes the owner's settings file the
same way, and with `--require-independent-approval` or `--reviewer-key-dir` the reviewer's too. `proposal approve` defaults `--signer-id` to the configured principal.
Which key signs as a principal is one lookup, the same on the CLI, the SDK
(`cx.signer(ID)`) and the MCP server (`cruxible_proposal_approve`): `--key`;
`CRUXIBLE_PRINCIPAL_KEY`, unless `CRUXIBLE_PRINCIPAL_ID` names another
principal; the settings file remembered for that principal on this instance;
the folder's identity record when it names that principal; the default key
directory. It is never another principal's key: with none found the command
refuses and names `cruxible context use --principal ID`, sourcing
`DIR/cruxible.env`, or `--key`.

A propose-only agent is a principal whose credential is `governed_write`: it
can author and propose, and the tier refuses approvals and activation. That
limit needs daemon auth; with auth off every process of the OS user is equally
trusted and could load another principal's settings. See the
[For AI agents](for-ai-agents.md#a-propose-only-agent) for the worked example.

## files

~~~text
cruxible files check [--catalog FILE] [--local-catalog FILE] [--root DIR]
  [--root-alias NAME=PATH]... [--json]
cruxible files compile --output FILE [--catalog FILE] [--local-catalog FILE]
  [--root DIR] [--root-alias NAME=PATH]... [--json]
cruxible files propose --file NAME --name NAME [--bundle FILE]
  [--catalog FILE] [--local-catalog FILE] [--root DIR] [--root-alias NAME=PATH]...
  [--dry-run|--commit] [--at OID] [--json]
~~~

`files` compiles, checks, and proposes governed `Document` files declared in
`.cruxible/files.yaml` (or `files.yaml`, plus an optional `.cruxible/files.local.yaml`
overlay). Source registration, snapshot ingestion, and `.cruxible/files.yaml`
sync (`export`, `plan`, `apply`) live under [`source`](#source).

Old `sources.yaml` and `sources.local.yaml` filenames refuse with
`cruxible.files.catalog_rename_required`. Rename them to `files.yaml` and
`files.local.yaml` in the same directory, then retry. There are no old command
names or fallback reads. Persisted format tags stay unchanged.

`files compile` reads the catalogued Documents' bytes client-side and writes a
path-free bundle; `files check` reports each one's alignment (aligned,
modified, ahead, pending, behind, diverged, untracked); `files propose` proposes
one file as its Document's next revision, compiling the catalog first unless
`--bundle` names a frozen one. This is the repair `next` names for a
`document_modified` row. The daemon never reads a submitted client path.

Governance and provenance explanations are `get` details:
`cruxible get Document:NAME --detail why`, `get KIND/ID --detail why`,
or `get CLM-... --detail why`; `--detail proof` reads the full accepted
envelope and facts.

Use --json on operation commands for machine-readable output. Run any command
with --help for its exact options.

## source

~~~text
cruxible source ingest PATH [--id SOURCE_ID] [--label NAME] [--media-type TYPE]
  [--replace] [--because TEXT] [--dry-run] [--no-accept] [--json]
cruxible source add [--id SOURCE_ID] [PATH ...] [--root NAME] [--uri URL --provider NAME]
  [--media-type TYPE] [--document-id ID] [--replace] [--because TEXT]
  [--workspace-root DIR] [--dry-run] [--no-accept] [--json]
cruxible source remove SOURCE_ID [--because TEXT] [--dry-run] [--no-accept] [--json]
cruxible source list [--class workspace|remote|snapshot] [--root NAME] [--path PATH]
  [--include-retired] [--limit N] [--cursor TOKEN] [--at OID] [--json]
cruxible source show SOURCE_ID [--detail summary|history|proof] [--at OID] [--json]
cruxible source landings SOURCE_ID [--limit N] [--cursor CURSOR] [--json]
cruxible source export [FILE] [--workspace-root DIR] [--force] [--json]
cruxible source plan [FILE] [--workspace-root DIR] [--json]
cruxible source apply [FILE] [--workspace-root DIR] [--because TEXT]
  [--dry-run] [--no-accept] [--json]
~~~

Manage governed `SourceRegistration` artifacts (`sources/<source_id>.json`) in
the accepted ledger. Sources come in three classes: `workspace` (repo-relative
paths under a logical `root`, default `"default"`), `remote` (external URIs
backed by a Provider), and `snapshot` (immutable CAS-backed external files up
to 16 MiB, UTF-8 or binary).

`source ingest PATH` uploads a local file into the universal CAS and registers
a `snapshot` source (deriving a content-addressed `source_id` unless `--id`
names a reusable slot; `--replace` advances an existing slot and triggers
incremental `citation_drifted` checks only on citing Claims). `source add`
registers a `workspace` or `remote` source; `source remove` retires a source
without removing historical proofs. `source list` and `source show` read the
governed source registry from the daemon, and `source landings` lists the
chronological Capture landing history (newest first, keyset-paged) for one
`SOURCE_ID` while respecting C14 body-access withholding.

`source export`, `source plan`, and `source apply` maintain `.cruxible/files.yaml`
(`format: cruxible-sources-v1`) as an optional Git-tracked declarative view of
governed sources, analogous to `vocabulary export|plan|apply`. `source apply`
also imports legacy `catalog_kind: portable` `.cruxible/files.yaml` files in
one governed change set. Machine-local root aliases live in gitignored
`.cruxible/files.local.yaml` (`root_aliases: {name: /abs/path}`).

Citing an external file in one step uses `--evidence-snapshot PATH[#ANCHOR|:LINES]`
on `set`, `add`, or `rebind` (UTF-8 supports anchors, line ranges, `--snapshot-section`,
and whole-file; binary snapshots support whole-file only). `--evidence-file`
stays strictly workspace-scoped and never silently promotes external paths to
snapshots.

## compiler

~~~text
cruxible compiler upgrade [--to DIGEST] [--name NAME] [--key FILE] [--no-accept]
  [--dry-run|--commit] [--at OID] [--yes] [--json]
~~~

With no `--to`, the upgrade targets the compiler the daemon runs; with no
`--name`, the proposal is named `upgrade-to-<revision label>`. Either way the
proposal pins the target's full digest and is bound to the exact accepted
head; HTTP (`POST /api/v1/{instance}/compiler/proposals` with `target`, `base`
and `proposal_name` all optional), MCP (`cruxible_compiler_upgrade`) and the
SDK (`propose_compiler_upgrade`) take the same defaults. Creating the proposal
is admin-only.

The upgrade's preview, proposal and review carry a typed `compiler_upgrade`
notice (`CompilerUpgradeNotice`: source and target digests and revision
labels, `one_way: true`, and its message): activation is one-way, because a
release whose daemon does not install the target compiler cannot open the
instance afterwards. Back up first ([Upgrading](upgrading.md#back-up-first)).

A compiler upgrade settles only with at least one signed approval, whatever
the approval policy says. When the policy asks for no independent approval,
any active ordinary principal's signature counts, the proposer's included, so
when you hold your signing key the command lands the upgrade itself: it
previews first (at an interactive terminal it then asks `Commit this
change?`; `--yes` commits without asking; `--commit --at OID` commits the
preview at OID), and the commit proposes, signs with your key and activates.
The key is `--key`, else `CRUXIBLE_PRINCIPAL_KEY` (which the settings
`cruxible init` remembers export), else your remembered settings or the folder's
identity record, else the default key directory
`$XDG_CONFIG_HOME/cruxible/keys/INSTANCE_ID/PRINCIPAL_ID/PRINCIPAL_ID.ed25519`
(default `~/.config`); the output names which. Activating needs admin.

Otherwise the command proposes and stops; `--json` returns a
`cruxible-compiler-upgrade-result-v1` record whose `outcome` is `landed` (with
the accepted coordinate) or `proposed` with a typed `reason` and `next`:
`independent_approval_required` (the policy needs an ordinary principal other
than the proposer, whose `cruxible proposal approve` activates it),
`signing_key_missing`, `accept_never` (`--no-accept`),
`activation_not_permitted`, `head_moved`, `recompiled`, `approvals_remaining`
or `refused`. A preview has no outcome. `--no-accept` proposes only: review it,
then sign through `cruxible proposal approve`, which activates it once that
signature completes it (`cruxible proposal activate` after `--hold`).

`proposal approve` finds the signing key the same way when `--key` is
omitted, and when none is found it refuses with the default path it checked
and the commands that load (`cruxible context use --principal ID`) or create
(`cruxible principal add ID --key-dir DIR`) one.

Activation validates the full target projection before advancing the signed
ledger. Installing or restarting a daemon does not upgrade an instance.
Historical generations keep their original compiler. The instance descriptor
retains its genesis compiler; inspection reports the active compiler from
accepted history. Unsupported transitions and downgrades are refused. Artifact
format migrations are separate work. See [Upgrading](upgrading.md) for the
whole flow, from installing a release to activating a compiler upgrade.

## secret

~~~text
cruxible secret set REALM/NAME [--epoch EPOCH] [--from-stdin | --from-file PATH | --from-env VAR]
  [--state-root DIR] [--json]
cruxible secret list [--realm REALM] [--state-root DIR] [--json]
cruxible secret remove REALM/NAME [--epoch EPOCH] [--state-root DIR] [--json]
~~~

Manage local operator-custody Provider secrets under
`<state-root>/daemon/provider-secrets/` (defaults to `CRUXIBLE_STATE_ROOT` or
`~/.cruxible`). These commands act strictly on local disk without talking to a
daemon or requiring a workspace; no HTTP route, MCP tool, or SDK method exposes
secret custody.

`cruxible secret set REALM/NAME` stores a credential epoch (auto-incrementing
`1`, `2`, ... when `--epoch` is omitted) and marks it active. Material is read
from a hidden interactive prompt by default, or from `--from-stdin`,
`--from-file`, or `--from-env`; values are never accepted as positional
arguments or flags and never echoed back. Rotating a secret writes a new active
epoch and takes effect on the next Provider run without changing governed Lines
or demoting `settle` Mandates.

`cruxible secret list` prints only non-secret metadata (`REALM/NAME`, epoch,
active marker, and `binding_identity_digest`). `cruxible secret remove` removes
one epoch (`--epoch`) or all epochs of `REALM/NAME`, updating the active pointer
and pruning empty directories.

Bind a Provider operation's declared secret slot to a logical `REALM/NAME`
reference in a Line (`secrets` in `LineInput`) or on a
direct run (`cruxible procedure run --secret SLOT.SECRET_SLOT=REALM/NAME`).

## sql

~~~text
cruxible sql [QUERY] [-f|--file FILE|-] [--param VALUE]...
    [--limit N] [--at GIT_OID|GEN] [--timeout-ms MS]
    [--no-truncate] [--full-ids] [--json]
~~~

Run one bounded, CTE-safe read-only SQL `SELECT` (or `WITH ... SELECT`) over
accepted logical ledger views (`claims`, `subjects`, `claim_types`,
`subject_kinds`, `pins`, `sources`, `capture_contracts`, `citations`, and
per-kind `v_<kind>` views). Exploratory inspection only — raw views are never
governed pipeline inputs.

The JSON request, including parameters, can carry up to 2 MiB.
Each query can return up to 64 columns and 2 MiB of JSON. SQLite limits a
single value or encoded record to 256 KiB and a compound SELECT to 16 terms.
`EXPLAIN` is unavailable. Use `v_<kind>` if the short name conflicts with
an internal view. The daemon runs up to four SQL requests at once. Retry
`cruxible.sql.busy` after an active query completes.

`cruxible sql` shares the exact endpoint, authorizer, redaction, row/byte
limits, and historical `--at` resolution of SDK `cx.sql(...)` and MCP
`cruxible_sql`. Repeat `--param` for positional `?` placeholders; JSON scalar
literals (signed 64-bit integers, finite floats, `true`, `false`, `null`, or
double-quoted strings) bind as typed values and other text binds as strings.
Pass a JSON-quoted string (for example `--param '"true"'` or `--param '"42"'`)
to force literal string binding when text would otherwise parse as a boolean,
number, or `null`. Pass `-` as `QUERY` or `--file PATH` to read SQL from stdin
or a file. Any refusal (syntax error, write/DDL/PRAGMA attempt, disallowed
view, out-of-range integer parameter, timeout, invalid `--at`, or oversized
result) exits non-zero with structured JSON diagnostics under `--json`.
