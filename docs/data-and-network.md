# Data and network

This inventory covers Cruxible 0.8.x. It was checked against the
[0.8.3 source](https://github.com/cruxible-ai/cruxible/tree/v0.8.3) and
the provider runtime pinned in `uv.lock` (`cruxible-provider-runtime==0.7.0`).
The security kit example below has its own version. Check the installed kit,
provider builds and enabled Lines when assessing a deployment.

Source references below use `core:` for `src/cruxible_core/` and `client:` for
`packages/cruxible-client/src/cruxible_client/`. The inventory is based on source and configuration review. Actual traffic
depends on your deployment.

## Files it writes

The daemon state root defaults to `~/.cruxible`. Set `CRUXIBLE_STATE_ROOT`
to move it to another durable directory. The daemon refuses temporary roots
such as `/tmp` and `/var/tmp` (`core:server/config.py`).

| Location under the state root | Contents | Source |
|---|---|---|
| `daemon/registry.db` | Instance registry | `core:server/registry.py` |
| `instances/<id>/` | Signed Git ledger, evidence bodies, projections, operational journals, credentials and leases. Treat the whole directory as sensitive. | `core:runtime/instance.py` |
| `instances/<id>/credentials/daemon_ed25519` | Unencrypted daemon signing key, mode 0600 | `core:governance/keys.py` |
| `daemon/runtime_credentials.db` | Credential metadata and SHA-256 hashes of bearer tokens | `core:server/credentials.py` |
| `daemon/bootstrap-secret` | Operator secret in an owner-only file when authentication is enabled. An operator can request an additional file. | `core:server/bootstrap_secret.py` |
| `daemon/provider-secrets/` | Locally stored provider secrets in plaintext, directories 0700 and files 0600 | `core:runtime/provider_runtime.py`, `core:providers/provider_local_runtime.py` |
| `daemon/logs/` | Default server and fatal logs. The request log rotates at 10 MiB with five backups. Request records include the method, route template, status, credential metadata, principal, scope and operation identifiers. The request logger omits the bearer token and body. | `core:server/config.py`, `core:server/request_logging.py` |
| `provider-environments/` | Installed provider environments and cached build inputs | `core:runtime/provider_runtime.py`, `core:providers/package_materialization.py` |

The client also writes outside the daemon state root.

| Location | Contents | Source |
|---|---|---|
| `$XDG_CONFIG_HOME/cruxible/keys/<instance>/<principal>/` (default under `~/.config`) | Default local signing key and `cruxible.env` settings. The latter can contain a plaintext bearer token. Both files use mode 0600. | `core:cli/principal_settings.py`, `client:authoring/principal_settings.py`, `core:governance/keys.py` |
| Project `.cruxible/` | Workspace identity and configuration, file catalog, floor files, vocabulary and generated Python types. The floor can contain readable copies of accepted values. | `client:contracts/workspace_layout.py` |
| `~/Library/LaunchAgents/` or `~/.config/systemd/user/cruxible.service` | Optional login service installed by `server install-service`. The service unit records the auth flag and launch arguments. | `core:server/service_install.py` |
| Temporary build directory | `provider publish` builds a project, lock and wheel locally and transfers installation inputs to the daemon. | `core:cli/provider_publish.py` |
| `$XDG_CACHE_HOME/cruxible/update-check.json` (default under `~/.cache`) | Last check time and latest known package version | `core:cli/update_check.py` |
| `~/.cruxible/cloud/sessions.json` (or `CRUXIBLE_CLOUD_SESSIONS_PATH`) | Saved Cruxible Cloud login sessions and bearer tokens, mode 0600 | `client:cloud/sessions.py` |
| `~/.cruxible/hook-cursors/` | Per-instance event cursors written by `cruxible hook check`, mode 0600 | `core:cli/commands/_event_cursor.py`, `core:cli/commands/hook.py` |

## What it listens on

- **Daemon.** The default Unix socket is `<state root>/run/daemon.sock`
  (0600) in an owner-only directory. On a fresh local setup authentication
  is off. Processes running as the same OS user can then claim any principal.
  Enabling authentication latches that requirement for the state root.
  See the [trust boundary](https://github.com/cruxible-ai/cruxible/blob/main/SECURITY.md#trust-boundary)
  and [isolated deployment](isolated-deployment.md)
  (`core:mcp/daemon.py`, `core:server/app.py`, `core:server/config.py`).
- **TCP.** An explicit TCP listener requires authentication. The daemon
  serves plain HTTP. Protect remote traffic with a trusted transport.
  Requests with a non-loopback browser Origin require an entry in
  `CRUXIBLE_ORIGIN_ALLOWLIST` (`core:server/config.py`, `core:server/app.py`).
- **MCP.** `cruxible mcp` uses stdio. It connects to the configured daemon
  or discovers a local one. It can start a daemon on the default socket
  with an admin ceiling and an allowlisted environment
  (`core:mcp/server.py`, `core:mcp/daemon.py`).
- **Console.** `cruxible console` opens a separate listener on `127.0.0.1`.
  A one-use URL token starts a browser session. The browser stores its session
  token in local storage for that origin. The listener checks Host and browser
  origin, serves static files and forwards only allowed read routes using
  the CLI's daemon credentials (`core:cli/commands/console.py`,
  `core:console/listener.py`, `core:console/routes.py`).

## Outbound network

CLI, SDK and MCP requests go to the selected daemon. If it is remote, that
can include workspace file contents submitted as evidence, proposals,
signatures and provider packages. Check the target before submitting data
(`client:transport/http.py`). The daemon disables FastAPI tracing,
metrics and log telemetry when the framework offers those options
(`core:server/app.py`). The following actions can contact other services.

| Action | Destination and data | Source |
|---|---|---|
| Install a provider or install one required by a kit | By default `pypi.org/simple` and `files.pythonhosted.org`, or configured provider indexes. Requests identify packages and wheels. Dependency downloads verify the expected digest, refuse redirects and cap each wheel at 512 MiB. | `core:providers/package_index.py`, `core:providers/package_materialization.py` |
| Activate a pipeline with a staged wheel | Without a supplied lock, the daemon runs `uv lock`. Resolution and dependency installation can contact package indexes with package names and versions unless the wheel was staged offline. | `core:providers/cas_code.py` |
| Publish a provider from a Python file | Client-side uv resolution and build can contact the configured package index for the runtime, build backend and dependencies. The packager imports the input file, so its top-level Python runs on the client. Use `--offline` with local wheels and cached build requirements for offline resolution. | `core:cli/provider_publish.py` |
| Pull, add, preview or update a registry kit | The named OCI registry (default `ghcr.io/cruxible-ai/kits`) receives repository, tag and blob requests. Registry authentication and blob downloads can involve other hosts. `kit status` checks registry tags with a five-second timeout unless `--offline` is set. | `client:kits.py`, `client:artifacts/registry.py` |
| Publish a bound ledger mirror | The configured Git remote receives accepted ledger refs and their Git objects, including governed state. For HTTPS, the mirror token goes to Git as a header via the process environment. | `core:ledger/ledger_mirror.py`, `core:ledger/git.py` |
| Run a Procedure, Line or Runbook | Providers can transmit inputs to external services. Enabled automation can run without an interactive client. See the example below. | `core:providers/provider_local_runtime.py` |
| Check for CLI updates | A GET to `https://pypi.org/simple/cruxible/` asks for the public release list. The check sends no workspace, instance, principal, installed version or usage data. It uses a 1.5-second timeout and refuses redirects. | `core:cli/update_check.py`, `core:cli/main.py` |
| Cloud login, deploy and pull (`cruxible login`, `deploy`, `pull`) | Contacts the configured Cruxible Cloud origin (`--api-url`, `CRUXIBLE_CLOUD_API_URL`, or the last saved login). `login` runs device authorization; `deploy` uploads a packed snapshot archive (ledger, evidence bodies and manifest, excluding credentials and private keys); `pull` downloads and verifies a snapshot archive. | `client:cloud/client.py`, `core:cloud/snapshot.py`, `core:cli/commands/cloud.py` |

**The update check.** The interactive CLI caches results for 24 hours and
starts a detached check when the cache is missing or stale. A later command
can show the upgrade notice on stderr. To disable it, set
`CRUXIBLE_NO_UPDATE_CHECK=1`, `NO_UPDATE_NOTIFIER=1` or `DO_NOT_TRACK=1`.
The check skips nonterminal stderr, CI, `--json`, `--offline`, `cruxible mcp`
and `cruxible server`. SDK calls do not launch the CLI check. Disabling this
check leaves explicit downloads and provider traffic enabled.

**Local provider traffic.** A local provider runs with the operator's
privileges. The runtime records endpoints contacted through instrumented
clients. A provider can use other network clients, so receipts alone cannot
establish that no other traffic occurred. See the
[runtime's egress model](https://github.com/cruxible-ai/cruxible-providers/blob/cruxible-provider-runtime-v0.7.0/packages/cruxible-provider-runtime/src/cruxible_provider_runtime/egress.py).

### Security kit providers

The [security 1.5.0 kit](https://github.com/cruxible-ai/cruxible-kits/tree/b4c5476f175efdfa3034a85a35e75b3cff2796a5/kits/security)
uses these services during the initial run and subsequent refreshes. Adopting
the [optional schedule](https://github.com/cruxible-ai/cruxible-kits/blob/b4c5476f175efdfa3034a85a35e75b3cff2796a5/kits/security/source/pilot/template.py)
adds a daily maintenance trigger at 14:00 UTC.

| Operation | Destination | Data sent |
|---|---|---|
| [OSV query](https://github.com/cruxible-ai/cruxible-kits/blob/b4c5476f175efdfa3034a85a35e75b3cff2796a5/kits/security/source/providers/security-osv-provider/src/security_osv_provider/osv.py) | `api.osv.dev` via `POST /v1/querybatch` and `GET /v1/vulns/{id}` | **Package identities and versions can include internal names.** Queries use package URLs or supported distro ecosystem, package name and version. Advisory lookups send advisory IDs. |
| [CISA KEV](https://github.com/cruxible-ai/cruxible-kits/blob/b4c5476f175efdfa3034a85a35e75b3cff2796a5/kits/security/source/pilot/definitions.py) | `www.cisa.gov` | GET of the public known exploited vulnerabilities feed |
| [FIRST EPSS](https://github.com/cruxible-ai/cruxible-kits/blob/b4c5476f175efdfa3034a85a35e75b3cff2796a5/kits/security/source/pilot/definitions.py) | `api.first.org/data/v1/epss` | Watched CVE IDs in the query string |
| [SARIF import](https://github.com/cruxible-ai/cruxible-kits/blob/b4c5476f175efdfa3034a85a35e75b3cff2796a5/kits/security/source/providers/security-sarif-provider/src/security_sarif_provider/manifest.yaml) | Local file | No external request |

The kit pins [web provider 0.7.2](https://github.com/cruxible-ai/cruxible-providers/blob/cruxible-provider-web-v0.7.2/packages/cruxible-provider-web/src/cruxible_provider_web/http.py).
Its `web.fetch` and `web.fetch.pages` operations check the initial target and
each redirect against the [address policy](https://github.com/cruxible-ai/cruxible-providers/blob/cruxible-provider-web-v0.7.2/packages/cruxible-provider-web/src/cruxible_provider_web/addresses.py).
They follow up to 20 redirects, reject private, loopback and link-local
addresses and connect only to checked addresses. Requests carrying custom headers refuse cross-origin
redirects. Other operations and provider versions can have different policies.

## Credentials it handles

- **Signing keys.** File-based Ed25519 keys are unencrypted. Keep each
  principal's key and settings outside the reach of other actors. With
  WebAuthn ES256 the authenticator retains the private key. See
  [Review and governance](review-and-governance.md#signature-algorithms-and-daemon-key-succession).
- **Bearer tokens.** The client can read a token from `cruxible.env` or
  `CRUXIBLE_SERVER_BEARER_TOKEN`. The daemon compares its hash against stored
  credential records (`core:server/credentials.py`).
- **Provider secrets.** Operators can use `cruxible secret` for local file
  custody or supply `CRUXIBLE_PROVIDER_SECRET_*` environment variables.
  The built-in resolvers try files before environment variables unless a
  reference selects a resolver. Lines carry logical references. The local
  runtime passes resolved values to the child by slot over an inherited
  pipe (`core:providers/provider_local_runtime.py`).
- **Registry and mirror credentials.** The client selects
  `CRUXIBLE_REGISTRY_USERNAME` and `CRUXIBLE_REGISTRY_PASSWORD` for the host
  specified by `CRUXIBLE_REGISTRY`. The mirror uses `CRUXIBLE_MIRROR_TOKEN`
  only for the exact HTTPS repository in `CRUXIBLE_MIRROR_TOKEN_URL`
  (`client:artifacts/registry.py`, `client:contracts/ledger_mirror.py`).
- **Cloud sessions and API keys.** `cruxible login` saves session tokens in
  `~/.cruxible/cloud/sessions.json` (mode 0600). `CRUXIBLE_CLOUD_API_KEY` and
  `CRUXIBLE_CLOUD_SESSION_TOKEN` supply credentials from the environment
  (`client:cloud/sessions.py`, `client:cloud/client.py`).

## What an agent can do through MCP, by tier

`CRUXIBLE_MODE` sets the process ceiling. It defaults to ADMIN unless
`CRUXIBLE_DEFAULT_READ_ONLY=1`. Credentials can narrow access. The table counts
tools added at each tier before an optional `CRUXIBLE_MCP_TOOLS` allowlist.
See the [tool-by-tool permissions](mcp-tools.md) and
`core:runtime/permissions.py`, `core:mcp/curation.py`.

| Minimum tier | Additional tools | Operations |
|---|---:|---|
| READ_ONLY | 11 | Read state, query, inspect proposals and evidence landings, check identity and server information |
| GOVERNED_WRITE | 7 | Propose writes, withdraw proposals, manage work leases and acknowledge or dismiss inbox items |
| GRAPH_WRITE | 2 | Approve and activate proposals under the instance's governance rules |
| ADMIN | 0 | All preceding tools. Administrative commands such as provider installation and compiler upgrades use the CLI or SDK. |

A tier permits a call. The approval policy still decides whose signatures
are required. See [Review and governance](review-and-governance.md).
