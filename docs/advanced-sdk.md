# Advanced Python SDK Reference

> For the one-page primary SDK guide (`Subject`, `cx.tx`, `cite`, `cx.pipeline`, `tx.stage`), see `packages/cruxible-client/README.md` (`python-sdk.md`). Low-level APIs live under `cruxible_client.advanced`.

`cruxible-client` is the Python client for a Cruxible daemon; `pip install
cruxible` installs it together with the daemon, CLI and MCP server. It is the
primary authoring surface for any agent that can run code (MCP serves agents
without one; the CLI serves the shell and people): `cruxible python script.py`
(or `-c CODE`, or `- <<'PY'`) runs a script with the CLI's own interpreter and
this SDK from any repository, and `.cruxible/schema.py` types the instance's
vocabulary. This is an
API reference. A Procedure is authored in one typed form, the `ProcedureSpec`;
`Sequence` is a thin typed builder over it. The reference also covers
contract-derived records, typed query and run results, and child calls. Names and typed handles are authoring inputs; exact versions and
hashes resolve in the daemon.

Coverage: the public `Cruxible` operations, returned authoring and run handles,
World access, typed values, source selectors, Procedure composition,
projection and signing helpers, package-root exports, public authoring-module
utilities, and the `CruxibleClient` methods. Wire request/response model names
link to their defining modules; `help()` on any public member gives its exact
signature and the next call to make.

## Contents

- [Conventions and lifecycle](#conventions-and-lifecycle)
- [Connection and state context](#connection-and-state-context)
- [Knowledge authoring](#knowledge-authoring)
- [Reads and discovery](#reads-and-discovery)
- [Evidence, predictions, and operational work](#evidence-predictions-and-operational-work)
- [Procedure entry points](#procedure-entry-points)
- [Write batches](#api-writebatch)
- [Changesets](#api-changesetdraft)
- [Drafts, intents, proposals, and approvals](#drafts-intents-proposals-and-approvals)
- [World and typed values](#world-and-typed-values)
- [Source selection](#source-selection)
- [Procedure composition and execution](#procedure-composition-and-execution)
- [Projections and workspace](#projections-and-workspace)
- [Signing capabilities](#signing-capabilities)
- [Exported contract constructors](#exported-contract-constructors)
- [Shared authoring inputs](#shared-authoring-inputs)
- [Lower-level HTTP client](#lower-level-http-client)
- [Errors and unsupported surfaces](#errors-and-unsupported-surfaces)
- [Import and module index](#import-and-module-index)
- [Examples](#examples)

## Conventions and lifecycle

Document-write foundations live in `contracts.doc_sections` and `contracts.write`.
`parse_sections`, `append_section`, and `replace_section` are pure byte operations:
ATX heading paths address subtrees; the empty path addresses the preamble after
frontmatter. Fenced headings, setext headings, and HTML headings are text. Edits
preserve newline style and return exact subtree digests for compare-and-set.
An append creating a file uses the agent's text, including any agent-authored
frontmatter. The agent chooses the file and heading paths.

`AppendSection`, `ReplaceSection`, `DocEditObservation`, `SectionEvidence`, and
`DocOutcome` describe document writes through CLI, MCP, and SDK. Section evidence
selects the heading and its own body, ending before the first child. An optional
`located_at` observation gives own words a file location. A ClaimType rule
admits its named contracts; a rule that admits own words also admits workspace
file and section citations, and `captured` evidence means a shaped payload
under a named CaptureContract. The primary typed lane carries the prose:

```python
with cx.tx(because="Record the decision and its basis together.") as tx:
    tx.update_raw(
        "project.work_item",
        "wi-1",
        status="ready",
        cite=cx.section("notes.md", heading="Decision", body="The checks passed."),
    )
outcome = tx.receipt.outcome
# Next: inspect outcome.docs[0].written and outcome.next, then cx.get("project.work_item/wi-1").
```

`cx.section(file, heading="slug", body=..., under=("Notes",))` names the
heading once: the heading line is written at the depth its place needs, and
the section cited is `(*under, heading)`. When `file` does not exist yet or
is empty, supplying `under=` initializes those parent headings automatically
(for example `# Notes`); on an existing populated document, a missing or
misspelled `under=` heading still refuses and lists the file's headings. The longer form
`cx.section(file, heading_path, text=..., under=())` takes `text` starting
with the heading line. Either appends a subtree that leaves one blank line
after it; with `replace=True` (and `expect=digest`) it replaces the named
subtree, or with `heading_path=()` the preamble. It
returns `authoring.section_evidence.AuthoredSection`, an immutable client-only
evidence object. Construction writes nothing. Accepted Subjects, their edits,
new Subject drafts' `.set(...).write(...)`, and `cx.set` accept it as evidence.
A shared evidence object authors its section once across a World write.

For an explicit batch, give `.append_section(..., id="basis")` or
`.replace_section(..., id="basis")` an ID and pass `batch.section("basis")`
as a change's `supported_by=` or `evidence=`. Both document methods return the
batch. Next: `batch.write()`, then inspect `outcome.docs[].written`.
`cx.file("notes.md").section("Decision")` continues to select existing text
for authoring-lane `supported_by=`; it does not carry a new edit.

Files are written after accepted or awaiting-approval admission. Dry runs report
digests and write nothing. Inspect `outcome.docs`: a concurrent edit can leave
`written=False` with a repair even after Claims were admitted. Document targets
also return a `files propose` follow-up. Citing-Claim reports are deferred.
Docs-only writes return the advisory `outcome.hint`: No Claim cites this text. If it records a belief or decision, add a Claim citing the section; to keep it as a note about Subjects, link it with an about change (cruxible note); a draft stays prose.

Signatures show actual types and defaults. An argument whose type includes
`None` is still required when no default is displayed. `*` begins keyword-only
arguments. Names beginning `api.` refer to `cruxible_client.contracts`.
`ProcedureSequence` is the imported alias of `authoring.procedures.Sequence`.
`Sequence[T]` in other annotations means the normal Python collection protocol.
Field tables preserve annotations: `ClassVar` members are class metadata, not
constructor arguments. `Field(...)` and dataclass factories express validation
constraints or generated defaults; they are not values callers must pass.

| Stage | Meaning | What it does not imply |
|---|---|---|
| Draft | An authored decision, possibly with read/coordinate assertions | No durable intent or acceptance yet |
| Prepare | Creates/updates a durable intent and preflights its candidate | No approval or acceptance |
| Submit | Submits the prepared candidate through governed proposal machinery | No approval or acceptance |
| Review | Obtains one exact candidate’s review | No signature |
| Approve | Signs/submits that exact reviewed candidate with supplied authority | No acceptance |
| Accept | Requests a signed accepted generation under current admission | No implicit refresh of agent-owned prose |
| Run | Requests admitted execution of accepted machinery | No guarantee of success or automatic acceptance of emitted proposals |

Accepted state and observed evidence are separate. A live context normally
resolves current head per accepted read; `at(...)` and typed refs select an
explicit coordinate. `cx.coordinate` is cached, not a freshness check. Methods
documented as using `cx.coordinate` use that exact last-observed/pinned value.
Operational queues, signing custody, and write authority are not rewound by a
historical reading context. World snapshots remain readable after the live
client moves. Borrowed contexts share their original connection’s lifetime.

Canonical values and typed contracts reject unsupported encodings. An object
with a `.value` does not implicitly serialize arbitrary Python. Use the declared
SubjectRef/LiteralValue forms for knowledge; use the declared
Procedure contracts for execution values.

All network operations may raise authentication, authorization, transport, or
typed daemon errors. Local shape/coordinate checks may raise `ValueError`,
`TypeError`, Pydantic validation errors, or SDK-specific errors. A transport
timeout after a write is an uncertain outcome: inspect the retained intent,
proposal, run, or installation before retrying. A `refused` result is not
necessarily a Python exception; inspect typed result status and diagnostics.

## Connection and state context

Import `Cruxible` from `cruxible_client`. Use `Cruxible.connect(...)` or
the context-manager form. Direct construction is an advanced injected-client
adapter; it does not perform the compatibility/orientation sequence of connect.

```text
Cruxible(
    *,
    client: CruxibleClient,
    instance_id: str,
    workspace: Path | None,
    access_profile: AccessProfile,
    clock: Any,
) -> Cruxible
```

All constructor arguments are required. `client` is the injected transport;
`instance_id` selects the daemon instance; `workspace` is expanded and resolved;
`access_profile` supplies the read/disclosure preference; `clock` is the injected
evaluation-time source. The object initially has no observed coordinate and owns
its transport. Prefer `connect()` for ordinary use so context and compatibility
checks run.

A Cruxible built on an injected client with no workspace (the internal
`_from_client(..., workspace=None)` path) still reads and writes accepted state:
`orient()` reports no floor, and members that need workspace files refuse with
`SourceSelectionError`.

| Setting | Default / behavior |
|---|---|
| `CRUXIBLE_ENV_FILE` | Used when `env_file` is omitted; loads allowlisted `CRUXIBLE_*` settings from a file (such as `DIR/cruxible.env`) into the connection without mutating `os.environ`. |
| `CRUXIBLE_SERVER_BEARER_TOKEN` | Used when `token` is omitted; never creates a principal or grants rights. |
| `CRUXIBLE_PRINCIPAL_ID` | Used when `principal_id` is omitted; the daemon checks it is a registered, active principal before any write and attributes the session to it; reads stay open. |
| `CRUXIBLE_CLI_CONTEXT_PATH` | Otherwise `~/.cruxible/client-context.json`. |
| `CRUXIBLE_CLIENT_TIMEOUT_S` | Ordinary HTTP read/write timeout: 180 seconds; connect/pool: 5 seconds. |
| Default access profile | `sdk-default`, classes `("instance", "public")`, disclose restricted existence `True`. |

Explicit target/instance/workspace arguments participate in the shared context
resolver. Workspace attachment, environment, and remembered context cannot
silently combine an instance with an incompatible transport. Resolve or repair
that mismatch instead of guessing a local instance.

<a id="api-cruxible-connect"></a>

### `Cruxible.connect`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
connect(
    *,
    context: str | Path | None = None,
    env_file: str | Path | None = None,
    target: str | None = None,
    instance: str | None = None,
    token: SecretStr | None = None,
    principal_id: str | None = None,
    workspace: Path | None = None,
    access_profile: AccessProfile | None = None,
    at: AcceptedCoordinate | api.AcceptedCoordinate | None = None,
) -> Cruxible
```

Opens a transport, checks client/daemon contract compatibility, resolves context, and ordinarily performs orientation. A supplied at skips live orientation and pins that coordinate.

**Conditions and effects:** ValueError/ContextResolutionError for missing or inconsistent context; EnvFileError for an invalid or improperly permissioned env file; IncompatibleDaemonVersion for a daemon in another major.minor release series (within one series, a differing authoring contract lets reads through and refuses each write before sending it); authentication/transport errors.

| Parameter | Default | Meaning |
|---|---|---|
| `context` | `None` | Remembered client-context JSON path; otherwise CRUXIBLE_CLI_CONTEXT_PATH or ~/.cruxible/client-context.json. |
| `env_file` | `None` | Env file path (for example DIR/cruxible.env); otherwise CRUXIBLE_ENV_FILE. Layered into this connection without mutating os.environ; explicit arguments and process environment variables take precedence. |
| `target` | `None` | Explicit HTTP(S) endpoint or unix:/absolute/socket. It does not select an arbitrary local instance directory. |
| `instance` | `None` | Daemon instance ID. Omission uses resolved workspace/client context. |
| `token` | `None` | Bearer credential as SecretStr; otherwise CRUXIBLE_SERVER_BEARER_TOKEN. |
| `principal_id` | `None` | Principal this session acts as; otherwise CRUXIBLE_PRINCIPAL_ID. With daemon auth off it is a claim of identity, not authentication; with auth on it must equal the credential's principal. |
| `workspace` | `None` | Client workspace root for source selection, projections, and configured floors. |
| `access_profile` | `None` | Declared access classes and disclosure preference; server authorization remains authoritative. |
| `at` | `None` | Explicit accepted coordinate. Omission follows the live/pinned object semantics stated above. |

<a id="api-cruxible-close"></a>

### `Cruxible.close`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
close() -> None
```

Closes an owning connection. Closing a context borrowed through at() leaves its owner’s transport open.

**Conditions and effects:** No automatic submission, acceptance, or workspace refresh.

<a id="api-cruxible-coordinate"></a>

### `Cruxible.coordinate`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
coordinate: AcceptedCoordinate
```

The pinned coordinate, or the live client's last observed coordinate.

This property performs no I/O. Live reads resolve current head in their
own request, so this value is not a freshness check. `print()` shows its short
Git OID; `repr()` keeps every digest.

<a id="api-cruxible-at"></a>

### `Cruxible.at`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
at(coordinate: AcceptedCoordinate | api.AcceptedCoordinate) -> Cruxible
```

Returns a borrowed pinned context without I/O. Accepted reads stay fixed; writes still undergo current admission.

**Conditions and effects:** The original connection must remain open; pinned context does not rewind operational queues or authority.

| Parameter | Default | Meaning |
|---|---|---|
| `coordinate` | Required | Exact accepted coordinate, not a timestamp or an instruction to refresh current head. |

<a id="api-cruxible-refresh"></a>

### `Cruxible.refresh`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
refresh() -> api.Head
```

Re-reads the accepted head through `CruxibleClient.head` (a pinned context re-reads its own coordinate) and records the observed coordinate. `Head` carries only `instance`, `coordinate` and `generation`; call `orient()` for the map.

**Conditions and effects:** A pinned context stays pinned; refresh does not accept proposals or update a local floor.

<a id="api-cruxible-block"></a>

### `Cruxible.block`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
block: ProjectionBlocks
```

Client-only declaration stamps; prose remains wholly agent-owned.

<a id="api-cruxible-vocabulary"></a>

### `Cruxible.vocabulary`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/vocabulary_file.py)

```text
vocabulary: Vocabulary
vocabulary.export(*, force=False) -> VocabularyExportResult
vocabulary.plan(path=None) -> VocabularyPlan
vocabulary.apply(path=None, *, rationale=None, accept="if_allowed") -> VocabularyApplyResult
```

The workspace's vocabulary file, `.cruxible/vocabulary.yaml`: every kind and field in one YAML input. `export()` writes the accepted vocabulary (shorthand where it round-trips, the full ClaimType input form otherwise, each entry checked by lowering it back); `plan()` reads at the export the file names and lists what it adds, replaces and retires, the Claims an enum mapping moves, and the daemon's write-free preflight; `apply()` submits the same members as one ordinary change set.

**Conditions and effects:** a kind or field the file leaves out is untouched; only `retired: true` retires. An edited field pins the digest its export read, so one changed since refuses at preflight. Export replaces an existing file only when nothing in it would be lost (it parses and states no change accepted state lacks); otherwise it refuses, naming the pending changes, unless `force=True`. Git is not consulted. The same request gives the same result as `cruxible vocabulary` and `cruxible_vocabulary_*`. `print()` on each result shows what the CLI prints; `repr()` is its first line and `model_dump()` the full model.

<a id="api-cruxible-enter"></a>

### `Cruxible.__enter__`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
__enter__() -> Cruxible
```

<a id="api-cruxible-exit"></a>

### `Cruxible.__exit__`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
__exit__(*_args: object) -> None
```

| Parameter | Default | Meaning |
|---|---|---|
| `_args` | `'<variadic>'` | Value required by the declared type; see operation semantics below. |

## Knowledge authoring

New ClaimType authoring emits a ClaimType v7 artifact whose evidence rules name
CaptureContracts by identity. Evidence rules define admissible capture contracts, roles, subject binding,
and attestation requirements. A derivational rule also requires exact producer and
input-Claim provenance, but never an allowlist of producing Procedures. Producer
permission is enforced through the existing Procedure mandates and governed
proposal approval. Historical ClaimType formats retain their original validation.

The compact derivation profile is `replay-verifiable-derivation-v2`; it requires
capture-contract and evidence-kind parameters, with no reducer digest parameter.

<a id="api-cruxible-changes"></a>

### `Cruxible.changes`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
changes(*, rationale: str | None=None) -> ChangeSetDraft
changes(*, because: str, subject: str | SubjectRef | CreatedSubject | SubjectCreationDraft | None=None) -> WriteBatch
```

With `rationale` (or nothing), returns a changeset builder retaining the last
observed coordinate for references and vocabulary. With `because`, returns a
`WriteBatch` of typed write changes: `.create(kind, key=...)`,
`.set(subject, field, value, ...)`, `.add(subject, field, value, ...)` and
`.retire(target, ...)` (with `subject=` naming the Subject of every change
that names none, `.set(field, value)` is enough; a `cx.new_subject(...)` draft
as `subject=` is created by the same write), sent as one change set by `.write(dry_run=False, accept="if_allowed", at=...)`, which returns the
`WriteOutcome` or raises `WriteRefusalError`.

**Conditions and effects:** No prepare/submit/accept at construction. The set admits or refuses as one governed decision.

| Parameter | Default | Meaning |
|---|---|---|
| `rationale` | `None` | Author-supplied explanation retained with this Claim/change decision. |
| `because` | `None` | Why: opens a `WriteBatch`, whose change set carries it as its rationale. |
| `subject` | `None` | With `because`: the Subject of every change that names none. |

<a id="api-cruxible-change-set"></a>

### `Cruxible.change_set`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
change_set(*, rationale: str | None = None) -> ChangeSetDraft
```

Opens a governed authoring `ChangeSetDraft` (equivalent to `cx.changes(rationale=...)` without the `because=` write-batch overload). Chain `.field(...)`, `.subject_kind(...)`, `.contract(...)`, `.capability(...)`, `.capture_contract(...)`, `.procedure(...)`, `.line(...)`, `.procedure_mandate(...)`, and `.trigger(...)` into one atomic proposal. Package and publish providers with `cruxible provider publish`.

| Parameter | Default | Meaning |
|---|---|---|
| `rationale` | `None` | Author-supplied explanation retained with this changeset proposal. |

### Defining a vocabulary

A vocabulary is SubjectKinds (how Subjects of a kind are named) and ClaimTypes
(their fields), defined together in one change set. This one defines a kind
`shop.part` keyed by its `sku`, an enum field and a relation to other parts.
[`ChangeSetDraft.field`](#api-changesetdraft-field) gives each field the short
form's defaults, so it admits its writer's own words (`because`) as evidence:

```python
changes = cx.changes(rationale="The parts vocabulary.")
changes.field("shop.part", "sku", "string{min_len: 1, max_len: 32}",
              description="The stock code; the key.", key=True)
changes.field("shop.part", "status", "enum[in_stock, discontinued]",
              description="Whether it can be ordered.",
              members={"in_stock": "Can be ordered.", "discontinued": "No longer sold."})
changes.field("shop.part", "replaces", "subject<shop.part>", many=True,
              description="Parts it supersedes.")
changes.subject_kind(name="shop.part", description="A stocked part.")
intent = changes.submit()          # intent.outcome.status: 'landed'
outcome = cx.set("shop.part/bp-2210", "status", "in_stock", because="On the stock list.")
```

`changes.prepare()` checks and lints the set without submitting. The
`create-state` agent skill (`skills/create-state`) says what makes a good kind,
field and enum before you define them. With floor delivery on, the daemon keeps `.cruxible/schema.py`
current: import the generated `Subject` classes (`from schema import ...`
with `.cruxible` on the checker's path) and a type checker
refuses a misspelled kind, field or enum member in a script. From any repository, `cruxible python script.py`
runs a script with the CLI's own interpreter and connection, and `cruxible python
--check script.py` type-checks it against the instance's cached stub with no
checker configuration.

<a id="api-cruxible-subject"></a>

### `Cruxible.subject`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
subject(
    *,
    subject: str | SubjectRef,
    pins: Sequence[ArtifactPin],
    lifecycle: ArtifactLifecycle,
) -> SubjectDraft
```

Builds a SubjectDraft from explicit identity, pins, and lifecycle.

**Conditions and effects:** No proposal until prepare/propose. Wrong ref kind or mismatched coordinate refuses.

| Parameter | Default | Meaning |
|---|---|---|
| `subject` | Required | SubjectRef or accepted canonical Subject address; a Claim is about this Subject. |
| `pins` | Required | Declared ArtifactPin dependencies. Exact pins belong to their artifact contract. |
| `lifecycle` | Required | Explicit artifact lifecycle record, including identity/version continuity. |

<a id="api-cruxible-claim-type"></a>

### `Cruxible.claim_type`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
claim_type(
    *,
    predicate: str | ClaimTypeRef,
    subject_kinds: Sequence[str],
    value_type: FieldType | str,
    cardinality: Cardinality | str,
    permitted_roles: Sequence[ClaimRole | str],
    referent_sensitivity: ReferentSensitivity | str,
    admission_policy: ClaimAdmissionPolicy,
    resolution_policy: ClaimResolutionPolicy,
    pins: Sequence[ArtifactPin],
    evidence_freshness: Duration | None,
    attestation_consequence_policy: ClaimAttestationConsequencePolicy | None = None,
    canonical_form: Sequence[str] | None = None,
    evidence: Sequence[str] = (),
    sources: Sequence[str | SourceRef] = (),
) -> ClaimTypeDraft
```

Builds a ClaimTypeDraft with explicit object, cardinality, role, evidence, admission, and resolution constraints.

**Conditions and effects:** Validates enum/contract values. Required parameters have no inferred default even when their type permits None.

| Parameter | Default | Meaning |
|---|---|---|
| `predicate` | Required | ClaimType reference or canonical predicate address. |
| `subject_kinds` | Required | Allowed Subject kinds. |
| `value_type` | Required | A native Contract type, such as `enum[open, closed]` or `subject<sec.package>`. Strings declare `max_len <= 256` and are one line. |
| `cardinality` | Required | one or many. It constrains the field; it does not hide live competing Claims on reads. |
| `permitted_roles` | Required | Claim roles admitted by this ClaimType. |
| `referent_sensitivity` | Required | Whether dependency sensitivity follows endpoint identity or its shell. |
| `admission_policy` | Required | Typed policy governing Claim admission. |
| `resolution_policy` | Required | Typed policy governing Claim resolution; separate from acceptance. |
| `pins` | Required | Declared ArtifactPin dependencies. Exact pins belong to their artifact contract. |
| `evidence_freshness` | Required | Optional freshness duration; only a field that sets one ages. None leaves it unspecified. See [freshness in 0.5.0](evidence-and-admission.md#what-freshness-does-and-does-not-do-in-060). |
| `attestation_consequence_policy` | `None` | Optional policy for consequences of accepted signed attestations. |
| `canonical_form` | `None` | Ordered transforms literal values are stored in; left out, a successor keeps its predecessor's. |
| `evidence` | `()` | Shaped CaptureContract names that back the field (the short form's `evidence`). Own words and workspace file and section citations need no entry. |
| `sources` | `()` | Retired: refuses with a repair naming `evidence`. |

<a id="api-cruxible-claim"></a>

### `Cruxible.claim`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
claim(
    *,
    subject: str | SubjectRef | SubjectKeyReference,
    predicate: str | ClaimTypeRef,
    value: CanonicalValue | SubjectRef | SubjectKeyReference | LiteralValue | ExactContent,
    role: ClaimRole | str,
    rationale: str,
    supported_by: EvidenceSelection | CaptureRef | None = None,
    copied_from: EvidenceSelection | CaptureRef | None = None,
    self_source: str | None = None,
    qualifier: str | None = None,
    effective_period: EffectivePeriod | None = None,
    revises: str | ClaimRef | None = None,
    dispositions: Mapping[str | ClaimRef, Disposition | str] | None = None,
    subject_definition: SubjectDraft | None = None,
    claim_type_definition: ClaimTypeDraft | None = None,
) -> ClaimDraft
```

Builds a ClaimDraft; may read accepted metadata to interpret objects and evidence, but does not submit.

**Conditions and effects:** Exactly one of supported_by, copied_from, self_source is required. Enforces typed reference/value compatibility, citation roles, independent-source restrictions, and unique normalized dispositions.

| Parameter | Default | Meaning |
|---|---|---|
| `subject` | Required | SubjectRef or accepted canonical Subject address; a Claim is about this Subject. |
| `predicate` | Required | ClaimType reference or canonical predicate address. |
| `value` | Required | Object value under the selected ClaimType; use SubjectRef or LiteralValue for the declared type. |
| `role` | Required | Normative, observation, environment_binding, or derivation role admitted by the ClaimType. |
| `rationale` | Required | Author-supplied explanation retained with this Claim/change decision. |
| `supported_by` | `None` | Independent selected evidence or an evidence-role CaptureRef. Exactly one evidence-source argument is required. |
| `copied_from` | `None` | Selected copied content or a reusable CaptureRef; does not upgrade it to independent evidence. |
| `self_source` | `None` | Explicit self-asserted source text. Exactly one of supported_by, copied_from, self_source. |
| `qualifier` | `None` | Optional qualifier of this Claim statement. |
| `effective_period` | `None` | Optional effective start/end instants, distinct from capture and acceptance times. |
| `revises` | `None` | Existing Claim identity to revise rather than minting a parallel lineage. |
| `dispositions` | `None` | Existing contender Claim IDs mapped to explicit dispositions. Duplicate normalized IDs refuse. |
| `subject_definition` | `None` | Subject draft carried with the Claim, if defining its Subject in the same operation. |
| `claim_type_definition` | `None` | ClaimType draft carried with the Claim, if defining its predicate in the same operation. |

<a id="api-cruxible-set"></a>

### `Cruxible.set`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
set(
    subject: str | SubjectRef,
    field: str | ClaimTypeRef,
    value: ClaimValue | SubjectRef | LiteralValue | NoneValue,
    *,
    because: str,
    evidence: Evidence | AuthoredSection | None = None,
    role: WriteRole | None = None,
    contend: bool = False,
    expect: WriteExpect | None = None,
    dry_run: bool = False,
    accept: Literal['if_allowed', 'never'] = 'if_allowed',
    at: AcceptedCoordinate | str | None = <this context's coordinate>,
) -> WriteOutcome
```

Puts one value in one field of one Subject. On a single-value field it replaces
the live value; the Claim it revises is found for you. A missing Subject of a
known kind is added in the same change set.

**Conditions and effects:** Accepts in the same call when the approval policy
and the caller's tier allow it; otherwise the outcome is `awaiting_approval` with
the eligible approvers and the approve call. `dry_run` runs every check and
writes nothing. By default the write refuses `cruxible.write.slot_changed` when
the field moved since this context's coordinate; after that refusal the context
has seen the new value, so setting again replaces it. A refusal raises
`WriteRefusalError` carrying the outcome. Each change carries its `verdict`; a
verdict other than `supported` comes with a warning in `outcome.warnings`.

| Parameter | Default | Meaning |
|---|---|---|
| `subject` | Required | The Subject as `kind/id`, or a typed SubjectRef. |
| `field` | Required | A field of the kind as `orient` names it, or the full predicate. |
| `value` | Required | An enum member, text, number or boolean; a Subject for a Subject-valued field; the text itself for exact content. |
| `because` | Required | Why; also the default self evidence. |
| `evidence` | `None` | `SelfEvidence`, `FileEvidence` (`PATH#ANCHOR`, or `file=PATH, lines=N` / `lines=(START, END)`, read from this workspace), `SectionEvidence`, `CaptureEvidence` or `ContractEvidence` (a shaped payload under a named CaptureContract), or a `cx.section(...)` that writes the section it cites. File and section citations are admitted wherever own words are. |
| `role` | `None` | Only when the field permits more than one role. |
| `contend` | `False` | Contest the live value instead of replacing it. |
| `expect` | `None` | Compare-and-set by value: refuse unless the field holds this value now (a list for several, `[]` for none). |
| `dry_run` | `False` | Check everything and write nothing. |
| `accept` | `'if_allowed'` | `'never'` only proposes. |
| `at` | this context's coordinate | The coordinate you read at; `None` checks against the head. |

<a id="api-cruxible-retire"></a>

### `Cruxible.retire`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
retire(
    target: str | ClaimRef | SubjectRef | SlotRef,
    *,
    because: str,
    reason: Literal['was-rescinded', 'was-wrong', 'superseded'] = 'was-rescinded',
    expect: WriteExpect | None = None,
    with_claims: bool = False,
    dry_run: bool = False,
    accept: Literal['if_allowed', 'never'] = 'if_allowed',
    at: AcceptedCoordinate | str | None = <this context's coordinate>,
) -> WriteOutcome
```

Ends one live Claim, named by Claim ID, by `SlotRef(subject=..., field=...)`
for a field that holds one value, or by `SlotRef(subject=..., field=...,
value=...)` for one of several. The Claims that depend on it retire with it,
in one change set. A Subject (`kind/id` or a `SubjectRef`) retires with its key
Claims; its other live Claims retire only with `with_claims=True`, and Claims
of other Subjects whose value it is refuse the write until they are re-pointed
or retired.

**Conditions and effects:** As `Cruxible.set`.

<a id="api-cruxible-add"></a>

### `Cruxible.add`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
add(
    subject: str | SubjectRef,
    field: str | ClaimTypeRef,
    value: ClaimValue | SubjectRef | LiteralValue | NoneValue,
    *,
    because: str,
    evidence: Evidence | AuthoredSection | None = None,
    role: WriteRole | None = None,
    expect_absent: bool = False,
    dry_run: bool = False,
    accept: Literal['if_allowed', 'never'] = 'if_allowed',
    at: AcceptedCoordinate | str | None = <this context's coordinate>,
) -> WriteOutcome
```

Adds one value to a many-valued field of one Subject, beside the values there.
A value already there is answered as done; `expect_absent=True` refuses
instead. `value=NoneValue(none=KEY)` adds a none: the field does not hold KEY.

**Conditions and effects:** As `Cruxible.set`.

<a id="api-cruxible-rebind"></a>

### `Cruxible.rebind`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
rebind(
    claim: str | ClaimRef | None = None,
    *,
    because: str,
    file: str | None = None,
    section: str | None = None,
    capture: str | CaptureRef | None = None,
    from_capture: str | CaptureRef | None = None,
    citation: str | None = None,
    dry_run: bool = False,
    accept: Literal['if_allowed', 'never'] = 'if_allowed',
    at: AcceptedCoordinate | str | None = <this context's coordinate>,
) -> WriteOutcome
```

Re-cites a Claim on the text it rests on now (`file="FILE#ANCHOR"` or
`section="FILE#Heading/Path"`), or on a fresh Capture (`capture=`) under the
same CaptureContract as the citation it replaces. The Claim keeps its value and
ID; its history shows one `rebound` revision. `citation` (12+ hex) picks the
citation when more than one matches. `from_capture=` instead of `claim`
re-binds every live Claim citing that Capture onto `capture=` (at most 500).

**Conditions and effects:** As `Cruxible.set`; a refusal raises `WriteRefusalError`.

<a id="api-cruxible-repin"></a>

### `Cruxible.repin`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
repin(
    targets: str | ClaimRef | SubjectRef | SlotRef | Sequence[str | ClaimRef | SubjectRef | SlotRef] | None = None,
    *,
    all_stale: bool = False,
    from_upstream: str | ClaimRef | SlotRef | None = None,
    allow_value_changed: bool = False,
    because: str,
    dry_run: bool = False,
    accept: Literal['if_allowed', 'never'] = 'if_allowed',
    at: AcceptedCoordinate | str | None = <this context's coordinate>,
) -> RepinOutcome
```

Re-pins stale `based-on` Claims onto current upstream versions in one atomic
closure (up to 500 Claim revisions) while preserving complete statement,
backing, citations, and non-`based-on` pins without manufacturing a
re-observation or re-bind. Traverses indexed reverse `based-on` edges so
affected grandchildren settle in the same atomic write, deduplicating diamonds
and refusing cycles.

Pass explicit `targets` (Claim IDs, `kind/id#field` slots, or whole Subject
refs), `all_stale=True` for bulk meaning-preserving repins, or `from_upstream=`
for stale dependents of one upstream Claim. Upstreams whose canonical value or
governed meaning changed (including enum member descriptions, ordered enum
rank, role, qualifier, or effective interval) classify as `value_changed` and
require `allow_value_changed=True` with unambiguous Claim targets (never
whole-Subject expansion, `all_stale=True`, or `from_upstream=`). Retired,
contested, non-supported, or historically unverified upstreams classify as
`retired_or_unverified` and are always refused. Claims whose own evidence is
stale, drifted, contested, or loses version-bound attestations on an authored
successor are blocked and left untouched.

**Conditions and effects:** Subject to normal governance and approval policy; a
refusal raises `WriteRefusalError` with the `RepinOutcome` attached.

<a id="api-cruxible-new-subject"></a>

### `Cruxible.new_subject`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
new_subject(
    kind: str,
    *,
    key: Mapping[str, str | int | bool | SubjectRef | SubjectKeyReference | SubjectCreationDraft] | str | int | bool | None = None,
    rationale: str | None = None,
    create_new: bool = False,
) -> SubjectCreationDraft
```

Drafts creating one Subject of `kind` by its key; core assigns the id (the
readable rendering of the canonical key, or a minted id). `key` maps each key
ClaimType to its value, or is the value when the kind has one key; omit it for
a minted kind. A key a live Subject already holds resolves to it;
`create_new=True` creates another holder of a `hint` kind's key. Pass the draft
to `ChangeSetDraft.subject` to say more about it in the same set, or use it in
a `WriteBatch` (`cx.changes(because=...)`) as `subject=` or as a Subject value:
the write creates it once, with the draft's `rationale` as the key Claims' own
words.

**Conditions and effects:** Writes nothing until `draft.submit()` or the containing change set is submitted.

<a id="api-cruxible-builtin-claim-type"></a>

### `Cruxible.builtin_claim_type`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
builtin_claim_type(name: str) -> ClaimTypeDraft
```

A ClaimType core ships (`semantic.alias`), as a draft to adopt. New instances
start with every builtin; an instance created before one shipped adopts it with
`draft.propose(proposal_name=...)`.

<a id="api-cruxible-section"></a>

### `Cruxible.section`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
section(
    file: str,
    heading_path: tuple[str, ...] | None = None,
    *,
    text: str | None = None,
    heading: str | None = None,
    body: str = '',
    under: tuple[str, ...] = (),
    replace: bool = False,
    expect: str | None = None,
) -> AuthoredSection
```

Carries a new section's text as evidence for one typed write: appends a heading
subtree under `under`, or with `replace=True` replaces `heading_path` (empty:
the preamble), checking `expect` against the prior subtree digest. The heading
path cites the resulting section. Give either `heading=` with `body=` (the
heading line is written for you and the cited path is `(*under, heading)`), or
`heading_path` with `text=` starting with the heading line. Pass it as `evidence=` to `cx.set`, `cx.add`
or a World write.

**Conditions and effects:** Construction writes nothing; the file is written when the write is admitted. Inspect `outcome.docs`.

<a id="api-cruxible-note"></a>

### `Cruxible.note`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
note(
    file: str,
    *,
    text: str,
    about: Sequence[str | SubjectRef],
    because: str,
    under: tuple[str, ...] = (),
    heading: str | None = None,
    dry_run: bool = False,
    accept: Literal['if_allowed', 'never'] = 'if_allowed',
    at: AcceptedCoordinate | str | None = <this context's coordinate>,
) -> WriteOutcome
```

Appends a section to `file` and links it `about` Subjects: a note, not a Claim.
`text` starts with the section's heading, or `heading=` names it once and
`text` is its body. One write, under the same governance
as any write; the same as `cruxible note` on the CLI. Each Subject's backlinks
list the note and say when the section changes after it.

**Conditions and effects:** As `Cruxible.set`. Next: `cx.backlinks(subject)`.

### `Cruxible.link`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
link(
    source: str,
    *,
    about: Sequence[str | SubjectRef] = (),
    guides: Sequence[str | ClaimTypeRef] = (),
    unlink: bool = False,
    because: str | None = None,
    proposal_name: str | None = None,
    dry_run: bool = False,
    accept: Literal['if_allowed', 'never'] = 'if_allowed',
    at: AcceptedCoordinate | str | None = <this context's coordinate>,
) -> WriteOutcome | GuidanceLinkOutcome
```

Links an existing section `about` Subjects, or a whole registered page as
review guidance; the same as `cruxible link` on the CLI. `source` names the
file by path or catalog name. `link("notes.md#Triage", about=[subject],
because=...)` is one write (a note), shown by `cx.backlinks(subject)`.
`link("guide.md", guides=["ClaimType:p"])` records the link on the file's
catalog entry and proposes the Document's next revision from the file's bytes
and its links (later `files propose` keeps them); it answers a
`GuidanceLinkOutcome` (`catalog_written`, `links`, `proposal`). `unlink=True`
removes the named links.

`because` belongs to an `about=` link, which requires it (a note is a write and
carries its why). A `guides=` link is a Document proposal and takes no
`because`: `cx.link("guide.md", guides=[...], because=...)` raises `TypeError`
(`because= goes with about=; a guides= link is a Document proposal`), and an
`about=` link without `because` raises `TypeError` too. `proposal_name` belongs
to a `guides=` link. A guidance page must be a catalogued Document first: an
uncatalogued page refuses `cruxible.link.file_unregistered`, and
`cx.files.add(path, document_id=..., document_kind=..., title=...,
media_type=..., governance_scope=(...))` registers it (see
[`Cruxible.files`](#api-cruxible-files)).

**Conditions and effects:** Naming both `about=` and `guides=`, or neither,
raises `WriteRefusalError` (`cruxible.link.*`) before anything is sent, saying
which link is which.
`files.yaml` is written only once the guidance proposal stands. Next:
`cx.backlinks(...)`.

<a id="api-cruxible-query-definition"></a>

### `Cruxible.query_definition`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
query_definition(
    *,
    definition: QueryDefinitionInput,
    vocabulary: Sequence[ClaimTypeRef] = (),
) -> QueryDraft
```

Builds a QueryDraft with optional coordinate assertions from referenced vocabulary. The authored form uses
`QuerySpecInput` from `cruxible_client.contracts.query.authored`:

```python
from cruxible_client.contracts.authoring.inputs import QueryDefinitionInput
from cruxible_client.contracts.query.authored import QuerySpecInput

spec = QuerySpecInput.model_validate({
    "query": "project.ready",
    "from": {"item": "project.work_item"},
    "where": 'item.status == "ready"',
    "fields": ["item", "item.status"],
})
draft = cx.query_definition(definition=QueryDefinitionInput(
    kind="query_definition", query_definition=spec,
))
```

Authored queries resolve names against the candidate vocabulary; omit the
optional `vocabulary` assertions for that form. See [saved questions](asking-questions.md#saved-questions-named-queries)
for filters, hops, includes and budgets.

**Conditions and effects:** A vocabulary ref not used by the query refuses. Ordinary Claim and artifact-definition queries share this API.

| Parameter | Default | Meaning |
|---|---|---|
| `definition` | Required | Typed definition being authored; use the exact input type shown in this operation’s signature. |
| `vocabulary` | `()` | World ClaimType references used by the query, retaining stale-reference assertions. |

<a id="api-cruxible-resume-intent"></a>

### `Cruxible.resume_intent`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
resume_intent(intent_id: str) -> Intent
```

Reads the latest durable intent, preflight, and observed proposal into a handle.

**Conditions and effects:** Does not prepare, submit, sign, accept, or restore process-local source locations/review tokens.

| Parameter | Default | Meaning |
|---|---|---|
| `intent_id` | Required | Durable authoring intent identity from this instance. |

<a id="api-cruxible-proposal"></a>

### `Cruxible.proposal`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
proposal(proposal_id: str) -> Proposal
```

Creates a local handle for an existing proposal ID.

**Conditions and effects:** Does not read, review, create, approve, or accept the proposal.

| Parameter | Default | Meaning |
|---|---|---|
| `proposal_id` | Required | Exact proposal identity, not a branch name or candidate revision inferred from head. |

<a id="api-cruxible-activate"></a>

### `Cruxible.activate`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
activate(proposal_id: str) -> api.ProposalActivationResult
```

Activates one proposal and returns its `ActivationReceipt` (`api.ProposalActivationResult` is `ActivationReceipt | ProposalRecompiled`; a `ProposalRecompiled` names the proposal the daemon proposed again at the head instead). Updates a live connection’s last observed coordinate.

**Conditions and effects:** A daemon act: signs no approval and writes nothing locally. The daemon's floor-refresh trigger delivers the floor to a workspace it serves; elsewhere `cx.refresh_workspace()` pulls it. Use cx.at(receipt.accepted_coordinate) for exact readback.

| Parameter | Default | Meaning |
|---|---|---|
| `proposal_id` | Required | Exact proposal identity, not a branch name or candidate revision inferred from head. |

<a id="api-cruxible-proposals"></a>

### `Cruxible.proposals`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
proposals(*, status: Literal['open', 'awaiting_readmit', 'settled', 'incomplete'] | None=None, limit: int | None=None, cursor: str | None=None) -> api.ProposalList
```

One page of proposals; follow `next_cursor` while `truncated`. Read one with `cx.get(proposal_id)`. `print(page)` shows the table `cruxible proposal list` prints; a proposal the daemon proposed again at the head reads `settled` with reason `superseded` and a `superseded_by` line naming its successor. A rejected or withdrawn entry carries `closed_by`, `closed_at` and `closed_reason`, and `print(page)` shows them under its row (`rejected by reviewer at 2026-11-18T15:29:21.560470Z: ...`, the reason cut at 200 characters; `cx.get` has it whole).

<a id="api-cruxible-refresh-workspace"></a>

### `Cruxible.refresh_workspace`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
refresh_workspace(
    *,
    at: AcceptedCoordinate | api.AcceptedCoordinate | None = None,
) -> api.FloorRefreshResult
```

Pulls the configured floor, at the accepted head unless `at` pins a coordinate, and reports refreshed/failed/not_configured. It is the SDK's pull for setups the daemon does not deliver to (a remote daemon, or delivery off).

**Conditions and effects:** Writes client workspace files; does not advance the reading context or check/repin projection blocks. A daemon delivering this workspace's floor is its only writer: over the local socket it writes now (head only); over TCP the refresh reports `failed` instead of writing a second copy.

| Parameter | Default | Meaning |
|---|---|---|
| `at` | `None` (head) | An accepted coordinate to pin the pull to. |

<a id="api-cruxible-file"></a>

### `Cruxible.file`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
file(path: str | Path) -> FileSelector
```

Reads a cataloged workspace file into a FileSelector using .cruxible/files.yaml and applicable local catalog settings.

**Conditions and effects:** Uncataloged/out-of-root selections and malformed catalogs refuse. File bytes are observed now, before prepare.

| Parameter | Default | Meaning |
|---|---|---|
| `path` | Required | Workspace/source path or destination; interpretation is stated by its owning operation. |

<a id="api-cruxible-files"></a>

### `Cruxible.files`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/files.py)

```text
files.add(name: str | Path | None = None, path: str | Path | None = None, *, document_id=None, document_kind=None, title=None,
          media_type=None, governance_scope=(), required_tier=None, public_uri=None,
          replace=False) -> FileCatalogEdit
files.remove(name: str) -> FileCatalogEdit
```

Catalogues a workspace file under a source name in `.cruxible/files.yaml`, or removes its entry: the same edits as `cruxible files add` and `cruxible files remove`, through the same code. The name is a stable handle the catalog maps to the file's current path; `files.add(path)` alone derives it from the path, as a write citing the file would. A write that cites an uncatalogued workspace file by path catalogues it on its own (`WriteOutcome.catalogued`), so `files.add` is for choosing the name or declaring a Document.

**Conditions and effects:** Writes only the catalog file. A relative path is read from the workspace root. An existing name refuses (`entry_exists`) unless `replace=True`. The Document fields are all or none: give `document_id`, `document_kind`, `title`, `media_type` and `governance_scope` together to declare a Document, or none of them for an evidence-only entry; some but not all raises `FileCatalogEditError` (`cruxible.files.catalog_edit_refused`, `entry_invalid`). A duplicate Document target refuses.

<a id="api-cruxible-sources"></a>

### `Cruxible.sources`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/source_file.py)

```text
sources.ingest(path: str | Path, *, source_id=None, label=None, media_type=None,
               replace=False, because=None, dry_run=False, accept="if_allowed") -> SourceMutationResult
sources.add(name_or_path=None, path=None, *, source_id=None, root="default",
            uri=None, provider=None, media_type=None, document_id=None,
            replace=False, because=None, dry_run=False, accept="if_allowed") -> SourceMutationResult
sources.remove(source_id: str, *, because=None, dry_run=False, accept="if_allowed") -> SourceMutationResult
sources.list(*, source_class=None, include_retired=False, root=None, path=None,
             limit=200, cursor=None, at=None) -> SourceListResponse
sources.get(source_id: str, *, detail="summary") -> Any
sources.export(path=None, *, force=False) -> SourceExportResult
sources.plan(path=None) -> SourcePlan
sources.apply(path=None, *, because=None, dry_run=False, accept="if_allowed") -> SourceApplyResult
```

Manages governed `SourceRegistration` artifacts (`workspace`, `remote`, and `snapshot` sources) in the accepted ledger, plus the optional declarative `.cruxible/files.yaml` view (`export`, `plan`, `apply`, including one-command migration from legacy `catalog_kind: portable` catalogs).

**Conditions and effects:** `ingest` uploads local bytes (UTF-8 or binary, up to 16 MiB) into the universal CAS and submits a `snapshot` source registration (`dry_run=True` validates without uploading bytes to CAS). `add` and `remove` register or retire governed sources in the ledger without mutating `.cruxible/files.yaml`. `export` refuses unapplied changes or unimported legacy entries unless `force=True`.

<a id="api-cruxible-snapshot"></a>

### `Cruxible.snapshot`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
snapshot(spec_or_path: str | Path, *, source_id: str | None = None,
         anchor: str | None = None, lines: tuple[int, int] | str | None = None,
         section: str | tuple[str, ...] | None = None, whole: bool = False,
         replace: bool = False, media_type: str | None = None) -> SnapshotEvidence
```

Builds a `SnapshotEvidence` value for one-step inline external-file evidence (`cx.set(..., evidence=cx.snapshot("/path/to/file.md#Anchor"))` or `cx.snapshot("/path/to/invoice.pdf", whole=True)`) or for citing an already-ingested snapshot slot (`cx.snapshot("brief-slot", section="Brief/Alpha")`).

**Conditions and effects:** Does not upload bytes until the enclosing write executes; with `dry_run=True`, the write validates the snapshot source and selection without writing bytes to CAS. Binary snapshots support whole-file citations only; passing a text selector against binary bytes refuses with `cruxible.snapshot.binary_selector_unsupported`. Passing `whole=True` together with `anchor`, `lines`, or `section` refuses with `cruxible.snapshot.selector_conflict`.

| Parameter | Default | Meaning |
|---|---|---|
| `spec_or_path` | Required | Local file path (with optional `#ANCHOR` or `:START-END` suffix) or registered snapshot `source_id`. |
| `source_id` | `None` | Explicit reusable snapshot slot name (otherwise derived from basename and content digest). |
| `anchor` | `None` | Exact unique text anchor inside a UTF-8 snapshot. |
| `lines` | `None` | Inclusive 1-based `(start, end)` line span (or `"START"` / `"START-END"` string) inside a UTF-8 snapshot. |
| `section` | `None` | Markdown heading path (`"Heading/Sub"` or tuple) inside a UTF-8 snapshot. |
| `whole` | `False` | When `True`, explicitly cites the whole snapshot file (mutually exclusive with `anchor`, `lines`, and `section`). |
| `replace` | `False` | When `True`, advances an existing named snapshot slot to the new content. |
| `media_type` | `None` | Optional explicit media type recorded on the snapshot source. |

## Reads and discovery

<a id="api-cruxible-capture"></a>

### `Cruxible.capture`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
capture(capture: str | CaptureRef, *, max_bytes: int=4 * 1024 * 1024) -> CaptureView
```

Reads retained capture metadata and available bytes at cx.coordinate. Does not refetch the external source.

**Conditions and effects:** Unavailable evidence is represented in CaptureView.result; .ref/.content refuse if the required material is unavailable.

| Parameter | Default | Meaning |
|---|---|---|
| `capture` | Required | Capture digest or typed CaptureRef to retained evidence; does not initiate acquisition. |
| `max_bytes` | `4 * 1024 * 1024` | Byte bound for this operation, in bytes. It is not permission to exceed effective daemon policy. |

<a id="api-cruxible-get"></a>

### `Cruxible.get`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
get(ref: str | TypedRef, *, detail: GetDetail = "summary", range: tuple[int, int] | str | None = None, field: str | ClaimTypeRef | None = None) -> KnowledgeCard
```

Reads one thing by reference; the daemon resolves the reference directly (never through search). `ref` is a typed Subject/ClaimType/Claim/Procedure/Query/Source ref (read at its coordinate) or any string an agent sees: `CLM-...` or a unique prefix, `kind/id`, a predicate (full or a unique leaf), `ClaimType:`/`Document:`/`Procedure:`/`query:`/`CaptureContract:<name>`, an artifact path, a proposal id or prefix (with or without `sha256:`; without it, the whole hex id or at least 8 hex characters), or an operational reference (`Line:<name>` or the Line identity digest `next` names, `CAP-<12+ hex>`/`Capture:<digest>`, `ResolutionContract:<name>`, `Mandate:<name>`, `ProcedureRun:<run_id>` or `RUN-<12+ hex>`; their cards live in `cruxible_client.contracts.operational_reads`), or a governance reference: `Trigger:<name>`, `Principal:<id>`, `ApprovalPolicy:instance`, `ProcedureRuntimePolicy:instance`, `Capability:<name>@N`, `Contract:<name>@N`, `Provider:NAME` or `Provider:NAME/BUILD`. A provider name selects its newest live build; tied registrations refuse with the exact builds and a `provider list` repair. Provider summaries use `GetProviderCard`; `history` and `proof` read that exact build. A Claim summary is a `ClaimView`; other summaries are the values-first card (`GetSubjectCard`, `GetClaimTypeCard`, ...) from `cruxible_client.contracts.get_reads`; other details carry their payload (`GetEvidence`, whose `value` is the Claim's whole value; `GetHistory`, newest first, with every page read, each revision with its `change` and `reason`; on a Subject `GetSubjectHistory`: its shell's revisions and every page of its field events (`GetFieldStated`, `GetFieldChanged` with `before`, `GetFieldReobserved`, `GetFieldRetired`), which `field=` narrows to one field; `GetBody`, whose `body_digest` names the whole body even when `range` reads part of it; the explain dict for `why`, on a Claim, Subject or Document; and for `proof` a `ClaimViewRecord` on a Claim or the envelope dict otherwise). A summary card shows a string value over 500 characters as a `TruncatedText` (`cruxible_client.contracts.read_values`: `preview`, `length`, and `read_whole`, the exact `{ref, detail, at}` read of the whole value at the generation it was previewed at), never as the value; `cx.read_whole(preview)` makes that read. An object value is a `ShownObject` (`object`, the value whole), so an object shaped like a preview or marker never reads as one. Query rows and Claim cells, `World.values` and write outcomes use the same types; a plain query row cell and a write's `after` name no `read_whole` (use `claims=True` for a cell's Claims; `after` is the value the write sent). The card's `coordinate` is the full accepted coordinate: the SDK asks the daemon for it (`full_coordinate`), where MCP and CLI summaries carry only the 12-hex git oid prefix and generation.

A Subject card read at the head lists `pending`: the open proposals that would write its fields (`proposal`, `fields`, `by`), while its values stay the accepted ones. Its `next` names `cx.backlinks(subject)` when a note or a cited section points at it, and `cx.get(proposal)` for each pending proposal. In `GetEvidence`, each Capture's `byte_length` says how many bytes it holds.

`print(card)` shows what `cruxible get REF --detail D` prints for the same read, at every detail (next-step lines in SDK syntax); a Claim summary, which the SDK reads as a `ClaimView`, prints that view's subject, value, verdict and revision; a `proof` prints as JSON, as the CLI prints it. `repr()` is the first line (or `kind: identity (detail)` when that line does not name the thing), and `str()` makes no request.

**Conditions and effects:** An unknown or ambiguous reference refuses with `cruxible.get.ref_not_found` or `cruxible.get.ref_ambiguous` and the nearest names; a detail that does not apply to the kind refuses naming the ones that do. A Document body over 64 KiB needs `range`. Inspect `kind` before using `value`.

| Parameter | Default | Meaning |
|---|---|---|
| `ref` | Required | Typed reference or any supported reference string. |
| `detail` | `"summary"` | `summary`, `evidence` (Claims), `why` (Claims, Subjects, Documents), `history`, `incoming` (Subjects: the Claims of other Subjects that point at it, `GetIncoming`), `pairs` (Subjects: the pair Subjects that name it, `GetPairs`), `runs` (Lines: their runs, `GetLineRuns`), `backlinks` (Subjects, ClaimTypes, Procedures: `GetBacklinks`), `proof`, or `body` (Documents). A detail that does not apply refuses `cruxible.get.detail_unsupported`, naming the ones that do. |
| `field` | `None` | With `detail="history"` on a Subject: narrow its field events to one field. |
| `range` | `None` | Document body bytes as `(start, end)` or `"start:end"`; `detail="body"` only. |

<a id="api-cruxible-read-whole"></a>

### `Cruxible.read_whole`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
read_whole(preview: TruncatedText) -> object
```

The whole value a `TruncatedText` previews, read exactly where it was previewed: the preview's `read_whole` read, `get(ref, detail="evidence", at=...)` at the generation it came from, so an older revision or a value since replaced returns the value that was previewed, never the head's. A preview with no `read_whole` (a plain query row cell, a write's `after`) raises `WholeValueUnavailable` (`cruxible.sdk.whole_value_unavailable`).

<a id="api-cruxible-read-whole-many"></a>

### `Cruxible.read_whole_many`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
read_whole_many(previews: Iterable[TruncatedText]) -> dict[str, object]
```

Many previews' whole values in few reads, keyed by each preview's `read_whole.ref`. Each value is exactly what `read_whole(preview)` returns, read where it was previewed: previews are grouped by the generation they name (`read_whole.at`) and each group is read through `claims/read-batch` pinned to that generation's git oid, at most 256 Claims and about 4 MiB of previewed text per read (400 long titles are two reads, not 400). Raises `WholeValueUnavailable` for a preview that names no read, for one Claim previewed at two generations (read each with `read_whole`; one is never re-pinned to the other), and when the daemon predates git-oid pinned batch reads.

<a id="api-cruxible-run-source-captures"></a>

### `Cruxible.run_source_captures`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
run_source_captures(run_id: str, *, include_derived: bool = False) -> list[RunSourceCapture]
```

Returns the bounded consumed source Captures for one `ProcedureRun` via `get ProcedureRun:<id> detail="evidence"`, avoiding the full `detail="proof"` payload and respecting C14 `BodyRestricted` withholding fail-closed. By default omits derived output Captures (`grade="derived"`) so callers get primary observed inputs (plus any withheld entries); pass `include_derived=True` to include derived Captures as well.

Next: read a Capture's bytes with `cx.capture(item.digest)` or inspect it via `cx.get(item.capture)`.

<a id="api-cruxible-orient"></a>

### `Cruxible.orient`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
orient(
    *,
    kind: str | None = None,
    section: api.OrientSection | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> api.OrientResult
```

Maps accepted state in one call at the context’s coordinate: each Subject kind with its live count and predicates (type, cardinality, enum members, accepted evidence as CaptureContract names), artifact counts, named queries, `you` (whether this caller can author, and why not), `attention` from the `next` queue, and `next` suggestions written as SDK calls. `kind` reads one kind in full with sample Subject IDs and the predicates that point at it (`incoming`). `section` pages one family: `documents`, `procedures`, `claim_types`, `subject_kinds`, `queries`, `operations` (the provider operations a Line can bind a slot to, each with the capabilities it serves), `capabilities`, `contracts`, `principals` or `policies`, the ledger's `generations`, `graph`, `pins`, `activity` or `sources`, or an operational one (`runs`, `running`, `lines`, `runbooks`, `captures`, `capture_contracts`, `predictions`, `mandates`). Read a capability in full with `get("Capability:<name>@N")`. When the workspace holds an exported floor, `floor` says its coordinate and how many generations it is behind; a connection without a workspace reports no floor.

There is no cross-kind name search: grep the exported floor under `.cruxible/floor/`, then `get` the reference you found.

`print(result)` shows the map as `cruxible orient` prints it; `repr()` is its first line and `model_dump()` the full model.

**Conditions and effects:** Follow `next_cursor` while `truncated`. A wrong kind is refused with the nearest kinds.

| Parameter | Default | Meaning |
|---|---|---|
| `kind` | `None` | One Subject kind to read in full. |
| `section` | `None` | One artifact family to page instead of the map. |
| `limit` | `50` | Kinds or section rows per page. |
| `cursor` | `None` | `next_cursor` from the previous page of the same view. |

<a id="api-cruxible-query"></a>

### `Cruxible.query`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
query(
    kind: str | None = None,
    *,
    where: Sequence[QueryFilter | Mapping[str, object]] | None = None,
    contains: str | None = None,
    select: Sequence[str] | None = None,
    follow: Sequence[
        QueryFollow | Mapping[str, str] | tuple[str, str] | tuple[str, str, QueryFollowDirection]
    ] | None = None,
    order_by: Sequence[str] | None = None,
    limit: int = 50,
    cursor: str | None = None,
    spec: QueryDefinitionSpec | None = None,
    name: str | QueryRef | None = None,
    params: Mapping[str, object] | None = None,
    at: AcceptedCoordinate | str | None = None,
    evaluation_time: datetime | str | None = None,
    status: Sequence[QueryClaimStatus] = ("live",),
    claims: bool = False,
    budgets: QueryBudgets | None = None,
    receipt: QueryReceiptDetail = "compact",
) -> QueryResult
```

Answers any question over accepted state in one call, exactly as the MCP tool
`cruxible_query` and `cruxible query` do. Exactly one mode:
compact (`kind` and/or `contains`, with `where`, `select`, `follow`,
`order_by`), a full `spec`, or a query `name` with `params`.

**Conditions and effects:** A `where` filter is `{"field": ..., "<op>": value}`
with one of `eq`, `ne`, `lt`, `lte`, `gt`, `gte`, `in`, `exists`, `contains`;
filters combine as all-of and `ne` also matches a Subject without the value.
Wrong kinds, fields, enum members and operators refuse with the nearest valid
names. `QueryResult` has `.rows` (dicts of values plus `flags`), `.columns`,
`.truncated`, `.next_page()`, `.pages()`, `.table()` and iterates its rows. `subject`, `subject_id` and `flags` are row metadata; a column with one of those names is served as `value.<name>`. A
live connection reads the current head; a pinned one reads its coordinate.
Row `flags` come from `stale`, `contested`, `contradicted`, `uncovered` and
`unsure_hold`. With `claims=True` each row also carries
`claims[column]`: a list of `{claim, value, verdict, status, role, qualifier?}`
(`QueryClaim`), where `status` is `accepted`, `conflicted`,
`overturned`, `ineligible` (its own verdict does not resolve, such as evidence
erased and read stale) or `retired`. A named query with `receipt="full"`
adds `receipt.replay`: `definition_path`, `result` (`ClaimQueryResult`) and
`execution` (`QueryExecutionReceipt`).

| Parameter | Default | Meaning |
|---|---|---|
| `kind` | `None` | A Subject kind, or a definition kind to list with typed columns: `ClaimType`, `Procedure`, `Trigger`, `Line`, `SubjectKind` (rule, keys, live `subjects`, `kit`), `CaptureContract` (sources, grade, `admitted_by`, `required_by`), `ProcedureMandate` (grant, scope, condition, state, `expires_at`) or `QueryDefinition` (parameters, result shape). |
| `where` | `None` | Typed filters or plain mappings, all-of. |
| `contains` | `None` | Case-insensitive text in any live Claim value; alone, across kinds. |
| `select` | `None` | Column fields; without it a kind shows up to 12 predicates. |
| `follow` | `None` | One-hop relations as `(field, alias)`, or `(field, alias, "reverse")` along another kind's predicate that points here; later fields read `alias.field`. |
| `order_by` | `None` | Fields, `-` prefixed for descending; `-last_changed` first lists recently changed Subjects first (`last_changed` also filters and selects). |
| `limit` / `cursor` | `50` / `None` | Rows per page (at most 500) and the `next_cursor` of the previous page. |
| `spec` / `name` / `params` | `None` | The spec and named modes. |
| `at` | `None` | A coordinate or git oid; the connection's otherwise. |
| `evaluation_time` | `None` | The instant flags are evaluated at; the connection's clock otherwise. |
| `status` | `("live",)` | Which Claims cells show: `live` (each slot's answer), plus opt-in `overturned`, `ineligible` or `retired`. Rows list live Subjects; `retired` also lists retired Subjects, each row then stating `lifecycle`. |
| `claims` | `False` | Also answer each cell's Claims as `rows[].claims[column]`. |
| `budgets` | `None` | Named query only: `QueryBudgets`, up to the definition's maximum; its own default otherwise. |
| `receipt` | `"compact"` | `"full"` adds a named query's replay receipt as `receipt.replay`. |

<a id="api-cruxible-since"></a>

### `Cruxible.since`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
since(
    generation: int,
    *,
    max_rows: int = 100,
    max_bytes: int = 65536,
    cursor: api.SinceCursor | Mapping[str, object] | None = None,
) -> api.SinceResult
```

Reads accepted history changes with row/byte bounds and snapshot-bearing continuation.

**Conditions and effects:** Reuse the returned cursor unchanged for the same selection. Does not synthesize changes from current files.

| Parameter | Default | Meaning |
|---|---|---|
| `generation` | Required | Starting generation sequence for accepted-history changes. |
| `max_rows` | `100` | Maximum returned rows for a bounded read. |
| `max_bytes` | `65536` | Byte bound for this operation, in bytes. It is not permission to exceed effective daemon policy. |
| `cursor` | `None` | Opaque continuation returned by the same operation; retains its selection/snapshot. |

<a id="api-cruxible-backlinks"></a>

### `Cruxible.backlinks`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
backlinks(
    ref: str | SubjectRef | ClaimTypeRef | None = None,
    *,
    file: str | None = None,
    section: tuple[str, ...] | None = None,
    limit: int = 25,
    cursor: str | None = None,
) -> api.BacklinksResult
```

What points into one target, one page at this context's coordinate. A Subject:
the notes about it, Documents linked about it, and the workspace sections its
live Claims cite. A ClaimType or Procedure: the Documents that guide it. `file`
and `section`: the live Claims resting on that section. Section rows carry
`drift` against the workspace file as it is now. The same as `cruxible
backlinks`; a Subject's `get` card names it when any exist.

**Conditions and effects:** A read from the backlinks index. `next_cursor` continues a cut page.

## Evidence, predictions, and operational work

<a id="api-cruxible-erase-capture"></a>

### `Cruxible.erase_capture`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
erase_capture(
    capture: str | CaptureRef,
    *,
    because: str,
    dry_run: bool | None = None,
    at: str | None = None,
) -> api.CaptureEraseResult
```

Erases one Capture's retained body under its contract's erasure rule. The bytes
are destroyed; the envelope, its contract and an erasure record (who, when,
`because`) stay, and Claims citing it read the evidence as erased. The default
previews (`status="would_erase"`); commit with `dry_run=False,
at=preview.coordinate.digest`, then `cx.rebind(claim, capture=fresh)` for each
Claim in `result.left_without_evidence`.

**Conditions and effects:** Only a contract that authorizes erasure allows it; it cannot be undone.

<a id="api-cruxible-predictions"></a>

### `Cruxible.predictions`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
predictions(claim: str | ClaimVersionReference) -> api.ResolutionContractsResult
```

Lists the accepted predictions (stored as resolution contracts) that test one Claim version, retired ones included. `claim` is a Claim ID resolved at this connection's coordinate, or an exact `ClaimVersionReference`.

<a id="api-cruxible-predict"></a>

### `Cruxible.predict`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
predict(contract: ResolutionContract | ResolutionContractInput) -> Prediction
```

Creates a governed proposal for an independent resolution contract over an already accepted hypothesis. The hypothesis may be a Claim ID (`ResolutionContractInput`); the daemon pins the exact version it resolves to. Returns proposal/intent identities.

**Conditions and effects:** Does not approve or accept the proposal.

Settlement has known limits in 0.5.0; see [freshness in 0.5.0](evidence-and-admission.md#what-freshness-does-and-does-not-do-in-060).

| Parameter | Default | Meaning |
|---|---|---|
| `contract` | Required | Typed contract or exact contract reference named by the signature. |

<a id="api-cruxible-settle"></a>

### `Cruxible.settle`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
settle(
    prediction: str | ResolutionContractReference,
    *,
    observation: str | ClaimVersionReference,
    trigger_event: TriggerEventReference | None = None,
    terminal_run_id: str | None = None,
    terminal_record_digest: str | None = None,
) -> PredictionSettlement
```

Evaluates and records settlement for a prediction named by contract name or bound window id (`RSC-...`) from an observation named by Claim ID; the daemon resolves the exact contract, window and Claim version. Returns the mechanical Boolean outcome and relation.

**Conditions and effects:** terminal_run_id and terminal_record_digest must be supplied together. Missing/non-Boolean outcome refuses; procedure success alone is not settlement.

An observation counts at the time its Claim version was accepted, or at that version's own per-Claim re-check observed by the window's close; the identical bytes and row sets that keep a Claim fresh do not settle a prediction. See [freshness in 0.5.0](evidence-and-admission.md#what-freshness-does-and-does-not-do-in-060).

| Parameter | Default | Meaning |
|---|---|---|
| `prediction` | Required | Contract name or bound window id (`RSC-...`); an exact contract reference is the advanced form. |
| `observation` | Required | Claim ID of the accepted observation; an exact Claim version reference is the advanced form. |
| `trigger_event` | `None` | Retained trigger-event reference, when the contract/run requires event binding. |
| `terminal_run_id` | `None` | Run whose terminal evidence supports settlement; supplied together with terminal_record_digest. |
| `terminal_record_digest` | `None` | Exact retained terminal record; supplied together with terminal_run_id. |

<a id="api-cruxible-attest"></a>

### `Cruxible.attest`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
attest(
    claim: ClaimRef | str,
    *,
    stance: ClaimStance,
    signer: ClaimAttestationSigner,
    because: str | None = None,
    evidence: Evidence | None = None,
    valid_until: datetime | None = None,
) -> ClaimAttestationAppendResult
```

Signs that the caller examined the exact Claim and appends it once. With neither `because` nor `evidence` it cites the Claim's own evidence; otherwise the daemon first makes or resolves the cited Captures from write's evidence options, at its head, and the statement signs them.

**Conditions and effects:** A signed append, never a proposal or generation; does not change the Claim's statement or sign a proposal approval. File and section evidence are read from this context's workspace; unobserved workspace evidence, or a workspace source with no accepted CaptureContract, refuses before signing.

| Parameter | Default | Meaning |
|---|---|---|
| `claim` | Required | Claim ID or typed ClaimRef; typed refs also assert their observed coordinate. |
| `stance` | Required | Signed attestation stance admitted by ClaimStance. |
| `signer` | Required | Caller-provisioned signing capability of the protocol required by this method. |
| `because` | `None` | Your own words, cited as a self-source Capture bound to the Claim. |
| `evidence` | `None` | One write evidence option: `SelfEvidence`, `SectionEvidence` (with `own_words`), `FileEvidence`, `CaptureEvidence` or `ContractEvidence`. |
| `valid_until` | `None` | Optional attestation expiry instant. |

<a id="api-cruxible-next"></a>

### `Cruxible.next`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
next(*, expiring_within: Duration | None = None) -> NextPage
```

Scans the attached workspace and reads actionable work with explicit access profile, evaluation time, and expiry horizon (`expiring_within` defaults to seven days, as `cruxible next`).

**Conditions and effects:** Inspect observed_domains/unobserved_domains; an empty page does not imply every possible domain was observed. `print(page)` shows what `cruxible next` prints (status, rows, repairs in SDK syntax, and `page.unobserved`, the reasons read from the workspace when `next()` observed it); `repr()` is its first line, and `str()` makes no request. Each row's `repair.command` is the SDK call that performs it (for example `cx.line('hourly').enable()`), leaving out an operand only the caller holds, such as the signer or the observation; it is `None` when the SDK has no method for that repair.

| Parameter | Default | Meaning |
|---|---|---|
| `expiring_within` | `None` (seven days) | A `cruxible_client.Duration`: how far ahead expiring evidence counts. Only fields that set `stale_after` expire; see [freshness in 0.5.0](evidence-and-admission.md#what-freshness-does-and-does-not-do-in-060). |

<a id="api-cruxible-duplicates"></a>

### `Cruxible.duplicates`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
duplicates(kind: str, *, limit: int | None = None, cursor: str | None = None) -> DuplicatesAuditResult
```

Lists possible duplicates of one kind: Subjects whose ids, aliases or values of
one predicate meet under a broad comparison (casefold, no punctuation, the
alias graph) but differ under the declared rules, and Subjects of a `hint` kind
that hold one key. Resolve with a `semantic.alias` and a retirement, or assert
`semantic.distinct_from`.

**Conditions and effects:** A pure, bounded read; a cut page carries `next_cursor`.

<a id="api-cruxible-audit"></a>

### `Cruxible.audit`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
audit(
    *,
    claim_type_identities: tuple[str, ...] = (),
    subject_kinds: tuple[str, ...] = (),
    max_rows: int = 100,
    max_bytes: int = 65536,
    cursor: api.AuditCursor | Mapping[str, object] | None = None,
) -> api.AuditResult
```

Reads a bounded ranking of visible Claim-verification work.

**Conditions and effects:** Does not alter accepted Claims or attest to correctness.

| Parameter | Default | Meaning |
|---|---|---|
| `claim_type_identities` | `()` | Optional audit filter by accepted ClaimType identities. |
| `subject_kinds` | `()` | Allowed or selected Subject kinds, depending on authoring versus audit. |
| `max_rows` | `100` | Maximum returned rows for a bounded read. |
| `max_bytes` | `65536` | Byte bound for this operation, in bytes. It is not permission to exceed effective daemon policy. |
| `cursor` | `None` | Opaque continuation returned by the same operation; retains its selection/snapshot. |

## Procedure entry points

<a id="api-cruxible-procedure"></a>

### `Cruxible.procedure`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
procedure(
    *,
    definition: ProcedureInput | ProcedureSequence,
) -> ProcedureDraft
```

Builds a ProcedureDraft from a `ProcedureInput` (`{kind: procedure, spec}`, the
one typed `ProcedureSpec`) or a `Sequence` (which builds that same spec). Each
slot names a capability (`{"capability": "workspace.file@1"}`); a Line binds it.

**Conditions and effects:** Current definitions use graph format 8. A
Procedure names no provider: each slot names a capability, and each extract a
record set of its CaptureKind's layout. How an accepted Procedure runs (directly, only as a Line, or not at all)
is the `runnable` field of `cx.get(f"Procedure:{name}")`.

| Parameter | Default | Meaning |
|---|---|---|
| `definition` | Required | Typed definition being authored; use the exact input type shown in this operation’s signature. |

<a id="api-cruxible-accepted-procedure"></a>

### `Cruxible.accepted_procedure`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
accepted_procedure(procedure: str | ProcedureRef) -> Procedure
```

Returns an accepted Procedure handle; a typed ProcedureRef retains its coordinate.

**Conditions and effects:** Does not execute; a name on a live context follows live reads. Use a pinned context or ref for a fixed selection.

| Parameter | Default | Meaning |
|---|---|---|
| `procedure` | Required | Procedure name or typed reference. |

<a id="api-cruxible-line"></a>

### `Cruxible.line`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
line(name: str) -> Line
```

Returns a handle on one accepted Line by name. Each handle call reaches the daemon.

**Conditions and effects:** Does not read or write by itself. A Trigger aimed at a Line does nothing until the Line is enabled; `cx.get(f"Line:{name}")` reads its enablements (pinned Line and Trigger versions, `evaluated_until`), Triggers, pending work and runs.

| Method | Effect |
|---|---|
| `.enable(*, dry_run=None, at=None) -> LineEnablement` | Enable forward-only under this connection's credential, pinned to the current Line and Trigger versions; never catches up. Needs governed write even for an observe-only Line; a proposing or settling Line needs a covering ProcedureMandate. Repeating it unchanged returns `outcome="already_enabled"`. |
| `.disable(*, dry_run=None, at=None) -> LineEnablement` | Stop admitting work automatically; admitted runs keep going. A stopped enablement returns `outcome="already_disabled"`. A retired Line can be disabled. |
| `.run(*, event=None, repeat=False, occurrence_id=None, resolution_contract=None, parameters=None) -> ProcedureRun` | Run the Line once now as one manual occurrence under its own inputs, budgets, authority ceiling and mandate; never selects or consumes a Trigger. `parameters` override the Line's for this run only, checked against the Procedure's params Contract; a run whose parameters differ from the Line's runs without the Line's mandate (it may propose, never settle). `event` is the retained Capture event a Line whose Procedure takes an event input runs on; an event its Triggers already admitted refuses unless `repeat=True`. May invoke providers, register captures, or submit proposals under admitted authority. |
| `.evaluate(*, since=None, until=None, dry_run=False, limit=100, cursor=None) -> LineEvaluateResult` | Turn a missed range into pending occurrences; never runs anything. `dry_run=True` only reports what the range makes eligible (no range needed); otherwise `since` and `until` are required. |
| `.dispatch(*, occurrence_id=None, limit=100, retry=False, cursor=None) -> LineDispatchResult` | Run pending occurrences under this connection's current authority. `retry=True` with an `occurrence_id` retries one closed occurrence. |
| `.ref` | `"Line:<name>"`, for `cx.get(line.ref)`. |
| `.name` | The Line's name. |

<a id="api-cruxible-runbook"></a>

### `Cruxible.runbook`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
runbook(name: str) -> Runbook
```

Returns a handle on one accepted Runbook by name. Each handle call reaches the daemon.

**Conditions and effects:** Does not read or write by itself.

| Method | Effect |
|---|---|
| `.preview() -> RunbookPreview` | What each step can read, write, call, settle, propose and set off, from accepted definitions only; nothing runs. |
| `.run() -> RunbookRunResult` | Run the steps now, in order, each Line as your manual run and each action fired as `action run` fires it; stops at the first step that fails or sends writes to review. Needs governed write. |
| `.ref` | `"Runbook:<name>"`, for `cx.get(runbook.ref)`. |
| `.name` | The Runbook's name. |

<a id="api-cruxible-pipeline"></a>

### `Cruxible.pipeline`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
pipeline(
    name: str,
    *,
    inputs: PipelineInput | Sequence[PipelineInput] | Mapping[str, PipelineInput],
    outputs: PipelineTarget | Sequence[PipelineTarget] | Mapping[str, PipelineTarget] | None = None,
    fn: Callable[..., Any] | None = None,
    refusals: Sequence[str | PipelineRefusalSpec] | Mapping[str, str | Mapping[str, Any]] = (),
    description: str | None = None,
    rationale: str | None = None,
    capture_contract: str | None = None,
    update_claim_type_evidence: bool = True,
    hard_caps: ProcedureLimits | None = None,
    decoding_limits: Mapping[str, int] | None = None,
) -> PipelineDraft
```

Builds a declarative single-target or multi-target pipeline anchored on typed targets (`Model.emit(cx, ...)`, `w.<kind>.emit(...)`, or inferred without `eval()` from `fn=` `*Row` `TypedDict` return annotations) and typed inputs (`cx.file_input(...)`, `cx.source_input(...)`, `cx.state_input(...)`). Synthesizes row Contracts, a derived CaptureContract, wrapper Contracts, a pure Capability, an optional refusal Contract, additive ClaimType evidence admission rules, and a Procedure graph pinned at one accepted coordinate. Call `.test(**inputs)`, `.preview()`, `.submit()`, `.publish_provider(file)`, and `.bind_line(...)` on the returned `PipelineDraft`, or stage registration/succession atomically inside `cx.tx(...)` via `tx.stage(pipe, ...)`.

For an in-place reducer upgrade, `pipe.publish_provider(file, wheelhouse=directory)` stages any additive Contracts, CaptureContracts and Capability before packaging. If independent approval is required for those definitions, the call returns their `Intent`. After acceptance, construct the draft again at the new head and repeat the publish. A completed build returns a package and an install result. After registration, construct a fresh draft for `tx.stage(pipe, provider=result.install.build, carry_lines=True)`. The CLI equivalent for a previously accepted Capability is `provider publish FILE --pipeline NAME --capability NAME.reduce@N --wheelhouse DIR`.

<a id="api-cruxible-file-input"></a>

### `Cruxible.file_input`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
file_input(
    name: str = "source",
    *,
    capture_contract: str,
    logical_source: str,
    path_param: str = "path",
    path: str | None = None,
    workspace: str | None = None,
    description: str | None = None,
) -> FilePipelineInput
```

Declares one workspace file input acquired via the builtin workspace file operation for `Cruxible.pipeline`. Pass a static workspace-relative `path` or leave `path=None` to bind a runtime parameter named `path_param`.

<a id="api-cruxible-files-input"></a>

### `Cruxible.files_input`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
files_input(
    name: str,
    *,
    glob: str,
    capture_contract: str | None = None,
    logical_source: str | None = None,
    max_files: int = 100,
    workspace: str | None = None,
) -> FilePipelineInput
```

Declares a bounded workspace glob input (`workspace.files@1`) for `Cruxible.pipeline`. Passes a path-ordered list of `CaptureView`s (empty list on complete zero-match enumerations); read each file's workspace path via `view.coordinate["relative_path"]`.

<a id="api-cruxible-source-input"></a>

### `Cruxible.source_input`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
source_input(
    name: str = "source",
    *,
    capture_contract: str,
    source_id: str | None = None,
    param: str | None = None,
    logical_source: str | None = None,
    workspace: str | None = None,
    max_age: str | timedelta | None = None,
    on_stale: Literal["refuse", "omit"] | None = None,
    on_unavailable: Literal["refuse", "omit"] | None = None,
    on_oversized: Literal["refuse", "omit"] | None = None,
    origins: Sequence[str] | None = None,
    description: str | None = None,
) -> SourcePipelineInput
```

Declares one governed Capture input for `Cruxible.pipeline`: either a live `SourceRegistration` (`source_id`, supporting workspace, snapshot, and remote sources with optional acquisition rules) or a direct `capture<K>` runtime input parameter (`param`).

<a id="api-cruxible-state-input"></a>

### `Cruxible.state_input`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
state_input(
    name: str = "state",
    *,
    query: str | None = None,
    claim_type: str | None = None,
    model: type[Any] | None = None,
    field: str | None = None,
    subject: str | None = None,
    subject_kind: str | None = None,
    subject_param: str | None = None,
    params: Mapping[str, str] | None = None,
    all: int | None = None,
    description: str | None = None,
) -> StatePipelineInput
```

Declares one accepted-state input for `Cruxible.pipeline`, reading an accepted `QueryDefinition` (`query`), accepted Claims by predicate (`claim_type`), or a typed `Subject` field (`model=` with explicit `field=`) directly into the pipeline reducer without rebuilding or re-approving the pipeline when baseline data changes. For `claim_type` or `model`/`field` reads, `subject` must be a bare canonical subject id (for example `"w01"`, not `"waiver/w01"`).

<a id="api-cruxible-admit-source-capture"></a>

### `Cruxible.admit_source_capture`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
admit_source_capture(
    source_id: str,
    *,
    capture_contract: str,
    content: bytes | str | None = None,
    logical_source: str | None = None,
    observed_at: datetime | None = None,
    uri: str | None = None,
    workspace: str | None = None,
    max_age: str | timedelta | None = None,
) -> SourceCaptureAdmissionResult
```

Admits one verified external observation under a live governed `SourceRegistration`, checking materialization, observed-only CaptureContract policy, byte budget, origin rules, and freshness, then recording the durable Capture envelope and trigger event. Needs governed write.

<a id="api-cruxible-automation"></a>

### `Cruxible.automation`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
automation(name: str) -> Automation
```

Returns a handle on one accepted automation Procedure by name for governed succession (`cx.automation(name).succeed(procedure=..., carry_lines=True).preview()`), Mandate renewal, and line carry-over without manual multi-artifact rewiring.

<a id="api-cruxible-whoami"></a>

### `Cruxible.whoami`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
whoami() -> api.WhoAmI
```

Who this connection acts as and where that came from, its permission mode and principal registration, and whether it can author here: `can_author` and `authoring_refusal` carry the code, detail and repair authoring would return.

<a id="api-cruxible-signer"></a>

### `Cruxible.signer`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
signer(principal_id: str | None = None, *, key: str | Path | None = None) -> LocalEd25519ApprovalSigner
```

The local approval signer of one principal (default: who this connection acts as), for `proposal.approve(signer=cx.signer("reviewer"), reviewed=review)`. The key is found as the CLI and the MCP server find it: `key`, else `CRUXIBLE_PRINCIPAL_KEY` unless `CRUXIBLE_PRINCIPAL_ID` names another principal, else the settings `cruxible init` or `cruxible principal add` remembered for that principal on this instance, else the folder's identity record when it names it (a local socket connection only), else the default key directory `cruxible init` uses for that principal. It is never another principal's key. The key must sit outside the workspace. Opening it reads nothing from the daemon: `approve` checks it against the signer's registered principal in its challenge and refuses a key the instance does not hold for that principal, or an unknown principal, signing nothing. With no key found it raises `SigningKeyError` naming the repair (`no signing key for principal nobody here; repair: pass cx.signer('nobody', key=FILE), or start this process with its settings loaded: ...`).

<a id="api-cruxible-kits"></a>

### `Cruxible.kits`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
kits() -> KitStatus
```

The kits installed here: versions, provider packages and their install state, requirements, and any kit add waiting on review. Adding, removing or checking for a newer release stays a CLI step (`cruxible kit add`, `kit remove`, `kit status`), which reads the kit directory or registry.

<a id="api-cruxible-inbox"></a>

### `Cruxible.inbox`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
inbox() -> Inbox
```

Returns a handle on the Line inbox: the items Lines posted for judgment through
a `post_inbox` terminal. Each handle call reaches the daemon.

**Conditions and effects:** An item is the payload exactly as posted (untyped
instance data) inside a core envelope: the Line, Procedure and node that posted
it, its dedupe key (payload, Line and node), how often it was seen
(`occurrences`), its first sighting and up to 5 most recent ones (each a run, its
time and the Captures its closure reached), its status and your latest
disposition. Posting never changes accepted state. The same payload posted again
by the same terminal, on any evidence, is one item seen again; if you already
decided it, it is `unread` again with that decision still shown. Reads need read permission; dispositions need governed
write.

<a id="api-cruxible-inbox-ack"></a>

### `Cruxible.inbox_ack`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
inbox_ack(item_id: str) -> InboxDispositionResult
```

Acknowledge one Line inbox item (shorthand for `cx.inbox().acknowledge(item_id)`).

<a id="api-cruxible-inbox-dismiss"></a>

### `Cruxible.inbox_dismiss`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
inbox_dismiss(item_id: str, *, reason: str) -> InboxDispositionResult
```

Dismiss one Line inbox item with its `reason` (shorthand for `cx.inbox().dismiss(item_id, reason=reason)`).

| Method | Effect |
|---|---|
| `.list(*, line=None, status=None, limit=None, cursor=None) -> InboxRows` | One page of compact rows, most recently posted first; follow `next_cursor`. `line` is a Line name; `status` is `unread`, `acknowledged`, `dismissed` or `linked`. |
| `.get(item_id) -> InboxItem` | One item whole: envelope, payload and its 10 most recent dispositions, newest first (`item.item.disposition_count`, on the envelope, counts them all). `item_id` may be a unique `INB-` prefix of 12+ hex digits. |
| `.ack(item_id) -> InboxDispositionResult` | Acknowledge it: seen, owed nothing further. Repeating the current decision records nothing (`recorded=False`). |
| `.dismiss(item_id, *, reason) -> InboxDispositionResult` | Dismiss it with a recorded reason. |
| `.link(item_id, *, proposal=None, subject=None) -> InboxDispositionResult` | Link it to the proposal you wrote, or to an accepted Subject (`kind/id`, such as a note). Name exactly one. |

An `InboxRows` holds `rows`, `truncated` and `next_cursor`. Each `InboxRow` is
`item_id`, `line`, `kind` (the posting terminal), `title` (a one-line reading
of the payload, at most 80 characters), `status` and `seen` (how many runs
posted it); `.get(item_id)` returns the whole item. Pass `row.item_id` to
`.get`, `.ack`, `.dismiss` or `.link`:

```text
page = cx.inbox().list(status="unread")
for row in page.rows:
    print(row.item_id, row.line, row.title)
cx.inbox().ack(page.rows[0].item_id)
```

<a id="api-writebatch"></a>

## `WriteBatch`

Import: `cruxible_client.authoring.sdk.WriteBatch`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

Obtained from `cx.changes(because=..., subject=...)`: value changes written
together as one change set, accepted or refused whole. Change and document
methods return the batch for chaining; `.section(id)` returns a citation,
and `.write()` sends the batch.

```text
append_section(file, text='', *, heading=None, under=(), name=None, id=None) -> WriteBatch
replace_section(file, section, text, *, expect=None, id=None) -> WriteBatch
section(id: str) -> SectionEvidence
create(kind, *, key=None, create_new=False, expect_new=False, role=None, evidence=None, label=None) -> CreatedSubject
set(*operands, subject=None, evidence=None, supported_by=None, role=None, contend=False, expect=None) -> WriteBatch
add(*operands, subject=None, evidence=None, supported_by=None, role=None, expect_absent=False) -> WriteBatch
retire(target: str | ClaimRef | SubjectRef | SlotRef, *, because=None, reason='was-rescinded', expect=None, with_claims=False) -> WriteBatch
write(*, dry_run=False, accept='if_allowed', at=<this context's coordinate>) -> WriteOutcome
```

`append_section` with `under=()` appends at the end of the file and is the
only document method that creates a missing file. With `under=("Heading",
...)` the file and that heading must already exist, and `replace_section`
needs the file: otherwise the write refuses `cruxible.doc.section_not_found` and writes
nothing. To start a new file under a heading, append the heading at the root
first.

`set` and `add` are spelled `set(field, value)` (about the batch's `subject`)
or `set(subject, field, value)`. `set` replaces a single-value field, `add` puts
one more value in a many-valued field, and `retire` ends one live Claim, by
Claim ID or `SlotRef(field=...)`, or a Subject (`kind/id`: its key Claims
retire with it, its other live Claims only with `with_claims=True`).
`append_section(file, heading="Decision", text="body")` names the heading
once; without `heading=`, `text` starts with the heading line. `create` makes a Subject of `kind` by its
key in the same write (`key` is the value of a kind's one key, or `{field:
value}` for each key field, a pair's end as `kind/id`, a handle or a draft;
none for a minted kind) and returns its handle, which `set`, `add` and another
`create`'s key take as a Subject; a key a live Subject holds lands on it
(`expect_new=True` refuses instead). A `cx.new_subject(...)` draft works
wherever a handle does:

```python
batch = cx.changes(because="Acme catalog 2026 adds the 2020 Civic.")
civic = batch.create("catalog.vehicle", key={"name": "honda-civic-2020"})
batch.add("catalog.part/bp-2210", "fits", civic)
print(batch.write())
# accepted (generation 10, bf79962037bd)
#   create catalog.vehicle/honda-civic-2020: created
#   add catalog.part/bp-2210 fits: catalog.vehicle/honda-civic-2020  [CLM-6a6b96c5…; verdict supported]
#   + subject catalog.vehicle/honda-civic-2020
# next: cx.get("catalog.vehicle/honda-civic-2020")
```

File and section evidence cite a workspace file by path; a file the catalog
does not name is catalogued once the write is admitted, and
`WriteOutcome.catalogued` lists it. `write()` returns the `WriteOutcome` (accepted
in the same call when the approval policy and the caller's tier allow it,
otherwise awaiting approval) or raises `WriteRefusalError`. The same changes
are `cruxible write` on the CLI and `cruxible_write` on MCP.

<a id="api-changesetdraft"></a>

## `ChangeSetDraft`

Import: `cruxible_client.authoring.sdk.ChangeSetDraft`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

Obtained from `cx.changes(rationale=...)`. Methods stage members; `prepare()`
preflights the whole set and `submit()` compiles and submits it in one request. `claim`, `procedure`, `query_definition`, `line`, `trigger`, policy,
contract, and attestation methods return this builder for chaining unless their
signature returns a pending ref. The pending Subject/ClaimType references may
be used by sibling Claims without pretending they already exist in accepted state.

| Field | Type | Default / construction |
|---|---|---|
| `rationale` | `str \| None` | `None` |

### Member semantics

| Member | Return and effect | Additional requirements |
|---|---|---|
| `claim` | Stages one Claim; returns builder | Same value/evidence rules as `Cruxible.claim`. |
| `subject` | Stages a definition; returns PendingSubjectRef | Sibling Claims may use it. |
| `field` | Defines (or edits) `<kind>.<name>` with the short form's defaults; returns PendingClaimTypeRef | Lowers through the function `claim-type propose` uses: own-words evidence rule, description, enum member meanings, `key=True` for a key. An edit carries live Claims. |
| `subject_kind` | Stages a SubjectKind: its keys, or minted | With no keys and not minted, takes the fields staged with `field(..., key=True)` for the kind. |
| `claim_type` | Stages a definition; returns PendingClaimTypeRef | Use succeed_claim_type for an accepted predecessor. |
| `succeed_claim_type` | Stages a full successor and closure dispositions | Exact reverse-pin closure; sibling reauthors retain Claim identity/subject/predicate. |
| `retire_claim_type` | Retires an accepted field; its live Claims retire with it | Several per set; lands when policy allows. CLI: `cruxible claim-type retire`. |
| `retire` | Stages an attributed Claim retirement | Explicit required dependents. |
| `signed_attestation` | Stages supplied signed bytes | Does not re-sign or accept them. |
| `attestation` | Reads/prepares the exact Claim, signs locally, then stages | Explicit signer; no implicit approval of the containing changeset. |
| `capture_contract`, `resolution_contract` | Stage typed definitions | Existing artifact contracts and normal admission apply. |
| `procedure`, `query_definition`, `procedure_mandate` | Stage the shared authoring inputs; `procedure` also takes a `Sequence` | Same validation as the corresponding individual draft. |
| `line` | Stages a Line naming its Procedure and acquisition policy | Runs on `cx.line(name).run()`; its Triggers act only once it is enabled; omitted budgets inherit Procedure hard caps; admission still checks live authority. |
| `trigger` | Stages a Trigger: one schedule aimed at one Line or internal action | A Line takes any schedule that supplies its input; an internal action takes a cadence, cron or generation-accepted schedule. Cron is always evaluated in UTC. |
| `subject_kind` | Stages a SubjectKind: how Subjects of one kind are named (keys or minted); returns builder | Key ClaimTypes are literal, one-valued and about this kind only; accepted or defined in the set. |
| `prepare` | Creates/preflights one durable intent | Atomic decision; malformed member refuses the set. |
| `submit` | Compiles and submits the whole set in one request; returns the `Intent` | A refused set returns the same diagnostics `prepare` reports. |

Definitions and successions precede dependent Claims during lowering. Two
members cannot write the same artifact path. A live Claim cannot be carried
unchanged through an object-kind change. The source of truth remains accepted
artifacts; staging a definition does not mutate accepted state.

<a id="api-changesetdraft-claim"></a>

### `ChangeSetDraft.claim`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
claim(
    *,
    subject: str | SubjectRef | SubjectKeyReference,
    predicate: str | ClaimTypeRef,
    value: CanonicalValue | SubjectRef | SubjectKeyReference | LiteralValue | ExactContent,
    role: ClaimRole | str,
    rationale: str,
    supported_by: EvidenceSelection | CaptureRef | None = None,
    copied_from: EvidenceSelection | CaptureRef | None = None,
    self_source: str | None = None,
    qualifier: str | None = None,
    effective_period: EffectivePeriod | None = None,
    revises: str | ClaimRef | None = None,
    dispositions: Mapping[str | ClaimRef, Disposition | str] | None = None,
    subject_definition: SubjectDraft | None = None,
    claim_type_definition: ClaimTypeDraft | None = None,
) -> ChangeSetDraft
```

Add one Claim to this changeset; the signature is `Cruxible.claim`'s.

| Parameter | Default | Meaning |
|---|---|---|
| `subject` | Required | SubjectRef or accepted canonical Subject address; a Claim is about this Subject. |
| `predicate` | Required | ClaimType reference or canonical predicate address. |
| `value` | Required | Object value under the selected ClaimType; use SubjectRef or LiteralValue for the declared type. |
| `role` | Required | Normative, observation, environment_binding, or derivation role admitted by the ClaimType. |
| `rationale` | Required | Author-supplied explanation retained with this Claim/change decision. |
| `supported_by` | `None` | Independent selected evidence or an evidence-role CaptureRef. Exactly one evidence-source argument is required. |
| `copied_from` | `None` | Selected copied content or a reusable CaptureRef; does not upgrade it to independent evidence. |
| `self_source` | `None` | Explicit self-asserted source text. Exactly one of supported_by, copied_from, self_source. |
| `qualifier` | `None` | Optional qualifier of this Claim statement. |
| `effective_period` | `None` | Optional effective start/end instants, distinct from capture and acceptance times. |
| `revises` | `None` | Existing Claim identity to revise rather than minting a parallel lineage. |
| `dispositions` | `None` | Existing contender Claim IDs mapped to explicit dispositions. Duplicate normalized IDs refuse. |
| `subject_definition` | `None` | Subject draft carried with the Claim, if defining its Subject in the same operation. |
| `claim_type_definition` | `None` | ClaimType draft carried with the Claim, if defining its predicate in the same operation. |

<a id="api-changesetdraft-signed-attestation"></a>

### `ChangeSetDraft.signed_attestation`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
signed_attestation(attestation: ClaimAttestation) -> ChangeSetDraft
```

Add an already signed statement, without changing its bytes or Claim.

It becomes accepted only when this changeset passes ordinary approval
and activation. The authenticated submitter need not be its signer.

| Parameter | Default | Meaning |
|---|---|---|
| `attestation` | Required | Already signed immutable ClaimAttestation envelope. |

<a id="api-changesetdraft-attestation"></a>

### `ChangeSetDraft.attestation`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
attestation(
    claim: ClaimRef | str,
    *,
    stance: ClaimStance,
    signer: ClaimAttestationSigner,
    valid_until: datetime | None = None,
) -> ChangeSetDraft
```

Sign an exact Claim and stage it in this governed batch.

| Parameter | Default | Meaning |
|---|---|---|
| `claim` | Required | Claim ID or typed ClaimRef; typed refs also assert their observed coordinate. |
| `stance` | Required | Signed attestation stance admitted by ClaimStance. |
| `signer` | Required | Caller-provisioned signing capability of the protocol required by this method. |
| `valid_until` | `None` | Optional attestation expiry instant. |

<a id="api-changesetdraft-subject"></a>

### `ChangeSetDraft.subject`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
subject(definition: SubjectDraft | SubjectShell | SubjectCreationDraft) -> PendingSubjectRef
```

Define one Subject inside this changeset, and return a ref to it.

A Claim member may still carry its Subject as a dependency draft; this
is for the Subjects a set defines that no single Claim owns.

The ref it returns is usable as `subject=` or `value=` in the same set,
which is what lets one changeset define a Subject and say something
about it without the caller retyping the address as a string.

| Parameter | Default | Meaning |
|---|---|---|
| `definition` | Required | Typed definition being authored; use the exact input type shown in this operation’s signature. |

<a id="api-changesetdraft-contract"></a>

### `ChangeSetDraft.contract`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
contract(definition: ContractInput, /) -> ChangeSetDraft
contract(name: str, /, *, version: int = 1, fields: Mapping[str, str | ContractFieldInput], description: str | None = None) -> ChangeSetDraft
```

Define one Contract version inside this changeset, backed by `ContractInput` and the shared authoring-input lowering.

| Parameter | Default | Meaning |
|---|---|---|
| `name` / `definition` | Required | Either a `ContractInput` or the Contract name (with `fields=`). |
| `version` | `1` | Contract version number (starting at 1). |
| `fields` | Required (with `name`) | Field name to closed Contract type spelling or `ContractFieldInput`. |
| `description` | `None` | Optional human-readable description of the Contract. |

<a id="api-changesetdraft-capability"></a>

### `ChangeSetDraft.capability`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
capability(definition: CapabilityInput, /) -> ChangeSetDraft
capability(name: str, /, *, version: int = 1, description: str, effect: Literal['pure', 'external_read', 'external_mutation'], in_: str, out: str) -> ChangeSetDraft
```

Define one Capability version inside this changeset, backed by `CapabilityInput` and the shared authoring-input lowering. `in_` and `out` name accepted or same-changeset Contract versions (`name@N`). Provider packaging and publishing stays on the `cruxible provider publish` CLI.

| Parameter | Default | Meaning |
|---|---|---|
| `name` / `definition` | Required | Either a `CapabilityInput` or the Capability name. |
| `version` | `1` | Capability version number (starting at 1). |
| `description` | Required (with `name`) | What the capability does, led by its result. |
| `effect` | Required (with `name`) | `pure`, `external_read`, or `external_mutation`. |
| `in_` | Required (with `name`) | Request Contract version (`name@N`). |
| `out` | Required (with `name`) | Result Contract version (`name@N`). |

<a id="api-changesetdraft-capture-contract"></a>

### `ChangeSetDraft.capture_contract`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
capture_contract(contract: CaptureContract | CaptureContractInputRecord) -> ChangeSetDraft
```

Define one CaptureContract inside this changeset.

| Parameter | Default | Meaning |
|---|---|---|
| `contract` | Required | Typed contract or exact contract reference named by the signature. |

<a id="api-changesetdraft-resolution-contract"></a>

### `ChangeSetDraft.resolution_contract`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
resolution_contract(contract: ResolutionContract) -> ChangeSetDraft
```

Define one ResolutionContract inside this changeset.

| Parameter | Default | Meaning |
|---|---|---|
| `contract` | Required | Typed contract or exact contract reference named by the signature. |

<a id="api-changesetdraft-procedure"></a>

### `ChangeSetDraft.procedure`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
procedure(*, definition: ProcedureInput | ProcedureSequence) -> ChangeSetDraft
```

Compose a Procedure with its Line and mandate in one existing changeset.

| Parameter | Default | Meaning |
|---|---|---|
| `definition` | Required | Typed definition being authored; use the exact input type shown in this operation’s signature. |

<a id="api-changesetdraft-procedure-mandate"></a>

### `ChangeSetDraft.procedure_mandate`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
procedure_mandate(definition: ProcedureMandateInput) -> ChangeSetDraft
```

Stage a typed mandate through the shared authoring-input lowering.

| Parameter | Default | Meaning |
|---|---|---|
| `definition` | Required | Typed definition being authored; use the exact input type shown in this operation’s signature. |

<a id="api-changesetdraft-line"></a>

### `ChangeSetDraft.line`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
line(
    *,
    name: str,
    procedure: str,
    bindings: Mapping[str, str] | None = None,
    findings: LineFindings | None = None,
    acquisition: Mapping[str, Mapping[str, object]] | None = None,
    max_authority: Literal["observe", "propose", "settle"] | None = None,
    trigger_input: str | None = None,
    parameters: CanonicalValue | None = None,
    budgets: Mapping[str, int] | None = None,
    occurrence_epoch: int = 1,
    retire: bool = False,
) -> ChangeSetDraft
```

Define one Line inside this changeset, naming its Procedure and slot bindings.

Define the Line with `line(...)`, then author its schedule with
`trigger(...)`. Cron expressions are always evaluated in UTC.

Lowering pins the Procedure's exact version (accepted at the base or defined
earlier in this same set) and binds every slot to one exact `{build,
operation}`: `bindings` maps a slot (or `<invoke node>.<slot>`) to
`provider[/build]#operation`; a slot left out is fitted, and exactly one live
operation must serve its capability and fit it. A Line runs when run
explicitly (`cx.line(name).run()`), or, once it is enabled
(`cx.line(name).enable()`), when a Trigger aimed at it fires; a Trigger aimed
at a Line that is not enabled does nothing. It inherits the Procedure's hard
caps as its budget unless one is given. `trigger_input` binds the triggering
Capture to one capture output (`<alias>.<field>`); the Line then accepts only
that field's exact CaptureContract event, and every Trigger aimed at it must
fire on it.

Lowering refuses a Procedure with an `exhaust_tap` node: no run path admits
one. `acquisition` maps a capture output (`<alias>.<field>`) to `{max_age,
on_unavailable, ...}`. `parameters` are the values of the Procedure's
`params`: a Line run's input is empty, so a value a Line supplies is declared
as a param (`line_parameters_refused` otherwise). `max_authority` (observe,
propose or settle) caps this Line below its Procedure's own capability and
defaults to it. A Line that proposes or settles also needs a live
ProcedureMandate covering its Procedure before it can run or be enabled
(enabling needs governed write even for an observe-only Line, which needs no
mandate).

| Parameter | Default | Meaning |
|---|---|---|
| `name` | Required | Definition identity name, not an arbitrary file path. |
| `procedure` | Required | Procedure name: accepted, or defined earlier in the same changeset. |
| `bindings` | `None` | Slot to `provider[/build]#operation`; a slot left out is fitted by capability. |
| `findings` | `None` | Which run finding kinds go to the Line's inbox (`{"inbox": [...]}`); omitted routes none. |
| `acquisition` | `None` | Per capture output (`<alias>.<field>`), its age bound and what to do when unavailable, stale or oversized. |
| `max_authority` | `None` | Most this Line may do: `observe`, `propose` or `settle`. Defaults to its Procedure's capability; effective authority is checked at admission. |
| `trigger_input` | `None` | Capture output (`<alias>.<field>`, of a call with that one capture field) receiving the exact triggering Capture; the Line accepts only that field's CaptureContract event, and Triggers aimed at it must fire on it. |
| `parameters` | `None` | The Procedure's `params` values, checked against its params Contract over its parameter defaults. |
| `budgets` | `None` | The Line's operating budget, within the Procedure's hard caps. |
| `occurrence_epoch` | `1` | Positive epoch distinguishing Line occurrence identity; it advances when the accepted event changes. |
| `retire` | `False` | Whether the authored Line is a retirement. Live Triggers aimed at it must be retired or retargeted in the same set. |

<a id="api-changesetdraft-trigger"></a>

### `ChangeSetDraft.trigger`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
trigger(
    *,
    name: str,
    schedule: AuthoringTriggerSchedule,
    line: str | None = None,
    action: InternalActionName | None = None,
    retire: bool = False,
) -> ChangeSetDraft
```

Define one Trigger inside this changeset: a schedule aimed at one target.
Name exactly one of `line` (an accepted Line, or one defined in this same
set) or `action` (a registered internal action: `floor.refresh`,
`evidence.sweep` or `prediction.anchor_retry`). A Line can
have several Triggers, and they do nothing until the Line is enabled.

`schedule` is a `CadenceSchedule(interval_seconds=...)`,
`CronSchedule(expression=...)`, `GenerationAcceptedSchedule()`,
`CaptureLandingByNameSchedule(capture_contract="security.advisory")` (from
`cruxible_client.contracts.authoring.models`) or
`WindowCloseAuthoringSchedule(window=...)` from the same module. A window is
`FixedWindow(...)` or
`CaptureEventByNameWindow(capture_contract="security.advisory", duration_seconds=60)`.
Prepare resolves the named live contract at the pinned base or in the same
ChangeSet, regardless of declaration order, and stores its exact identity, digest
and pins. Inspect `intent.resolved_trigger_contracts` before submitting.
Capture-based authoring takes a contract name only; exact `event` selectors
are refused. With `retire=True`, core retains the predecessor's stored schedule
and target without resolving a contract; the supplied schedule is ignored.
Contract succession still needs the existing dependency-closure dispositions. Cron
expressions are always evaluated in UTC: convert local times first (09:00 New
York in winter is 14:00 UTC); a schedule that names a timezone is refused. An
internal action takes a cadence, cron or generation-accepted schedule. A Line takes any schedule that supplies
its input: a Line with `trigger_input` needs one that fires on its exact
CaptureContract event. No Trigger fires retroactively: a new cadence first
fires one interval after acceptance, a cron schedule at its first instant
after acceptance, and Captures and windows count only when strictly after it.

```python
from cruxible_client.contracts.triggers import CronSchedule

draft = cx.changes(rationale="Triage new findings each weekday morning")
draft.line(name="triage", procedure="triage-procedure")
draft.trigger(
    name="triage-weekdays",
    schedule=CronSchedule(expression="0 14 * * 1-5"),  # 09:00 New York (EST), in UTC
    line="triage",
)
draft.submit()
```

| Parameter | Default | Meaning |
|---|---|---|
| `name` | Required | Trigger identity name (`triggers/<name>.json`). |
| `schedule` | Required | Cadence, cron (UTC), generation accepted, capture landing, or window close. |
| `line` | `None` | Accepted or same-set Line this Trigger runs; omit when naming an action. |
| `action` | `None` | Registered internal action this Trigger fires (cadence or cron only); omit for a Line. |
| `retire` | `False` | Whether the authored Trigger is a retirement. |

<a id="api-changesetdraft-query-definition"></a>

### `ChangeSetDraft.query_definition`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
query_definition(
    definition: QueryDefinitionInput,
    *,
    vocabulary: Sequence[ClaimTypeRef] = (),
) -> ChangeSetDraft
```

Add a named query after its vocabulary definitions in this changeset.

| Parameter | Default | Meaning |
|---|---|---|
| `definition` | Required | Typed definition being authored; use the exact input type shown in this operation’s signature. |
| `vocabulary` | `()` | World ClaimType references used by the query, retaining stale-reference assertions. |

<a id="api-changesetdraft-claim-type"></a>

### `ChangeSetDraft.claim_type`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
claim_type(definition: ClaimTypeDraft | ClaimType) -> PendingClaimTypeRef
```

| Parameter | Default | Meaning |
|---|---|---|
| `definition` | Required | Typed definition being authored; use the exact input type shown in this operation’s signature. |

<a id="api-changesetdraft-retire"></a>

### `ChangeSetDraft.retire`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
retire(
    claim: str | ClaimRef,
    *,
    reason: ClaimRetirementReason,
    effective_until: datetime | None = None,
    dependents: Sequence[ClaimRetireDependent] = (),
) -> ChangeSetDraft
```

Retire one accepted Claim, and its live closure, inside this changeset.

Takes a Claim ID in either spelling the SDK's rows and refs use
(`CLM-...` or `Claim:CLM-...`). The member carries the one canonical bare
spelling as `retires`, which is what keeps two spellings of one
retirement on one member identity and one digest. `Cruxible.retire` is
the typed write verb for the common case: it computes the closure.

| Parameter | Default | Meaning |
|---|---|---|
| `claim` | Required | Claim ID or typed ClaimRef; typed refs also assert their observed coordinate. |
| `reason` | Required | Attributed reason for refusal, retirement, or operational action as specified by the API. |
| `effective_until` | `None` | Optional effective-end instant for retirement. |
| `dependents` | `()` | Explicit dependency-closure dispositions required by retirement or ClaimType succession. |

<a id="api-changesetdraft-field"></a>

### `ChangeSetDraft.field`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
field(
    kind: str,
    name: str,
    value_type: FieldType | str,
    *,
    description: str | None = None,
    many: bool | None = None,
    members: Mapping[str | int | bool, str] | None = None,
    key: bool = False,
    default_role: ClaimRole | str | None = None,
    evidence: Sequence[str] | None = None,
    canonical_form: Sequence[str] | None = None,
    sources: Sequence[str] = (),
) -> PendingClaimTypeRef
```

Define (or edit) one field of a kind, with the short form's defaults. The
same request through `cruxible claim-type propose` gives the same ClaimType and
digest. `prepare()` returns its lint. `evidence=[...]` lists the shaped
CaptureContracts that back the field; own words and workspace file and section
citations need no entry. `sources=` is retired and refuses.

```python
from cruxible_client.contracts.shapes import EnumType

changes = cx.changes(rationale="Project items.")
changes.field("dev.item", "slug", "string{pattern: \"^[a-z0-9-]+$\", max_len: 80}",
              description="The item's short name.", key=True)
changes.field("dev.item", "state", EnumType(members=("open", "done")),
              description="Whether it is done.",
              members={"open": "Not done.", "done": "Done."})
changes.field("dev.item", "blocks", "subject<dev.item>", many=True,
              description="Items it blocks.")
changes.subject_kind(name="dev.item", description="A planned piece of work.")
intent = changes.prepare()   # intent.warnings: the lint, each naming its field
intent.submit()
```

<a id="api-changesetdraft-retire-claim-type"></a>

### `ChangeSetDraft.retire_claim_type`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
retire_claim_type(
    predicate: str | ClaimTypeRef,
    *,
    reason: ClaimRetirementReason = "superseded",
) -> ChangeSetDraft
```

Retire one accepted field. Its live Claims retire with `reason`; retired
Claims and Documents in its closure are carried.

<a id="api-changesetdraft-succeed-claim-type"></a>

### `ChangeSetDraft.succeed_claim_type`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
succeed_claim_type(
    successor: ClaimTypeDraft | ClaimType,
    *,
    dependents: Sequence[ClaimTypeSuccessionDependent] = (),
) -> ChangeSetDraft
```

Succeed one accepted ClaimType, and settle its closure, in this set.

Vocabulary evolution is one epistemic move -- "I need this distinction,
and here is everything it changes" -- so it lands in the same signed
generation as the Claims that speak the new vocabulary. Write the
dependents with `carry`, `rescind`, `retire` and `re_author`; the
closure must be exact, and preflight names every member of it that is
still missing.

| Parameter | Default | Meaning |
|---|---|---|
| `successor` | Required | Complete successor ClaimType naming its predecessor. |
| `dependents` | `()` | Explicit dependency-closure dispositions required by retirement or ClaimType succession. |

<a id="api-changesetdraft-subject-kind"></a>

### `ChangeSetDraft.subject_kind`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
subject_kind(
    *,
    name: str,
    keys: Sequence[str] = (),
    uniqueness: Literal['unique', 'hint'] | None = None,
    minted: bool = False,
    description: str | None = None,
    retire: bool = False,
    normalizers: Mapping[str, KeyNormalizer] | None = None,
) -> ChangeSetDraft
```

Declares how Subjects of one kind are named: by key ClaimTypes, or minted.
Every new Subject is of a kind with an accepted SubjectKind. `keys` names the
key ClaimTypes in key order (each about this kind only, literal and one-valued,
accepted or defined in the same set); `uniqueness` `unique` (the default)
refuses a second Subject with the same key, `hint` only surfaces it in the
duplicates audit. `minted=True` has core mint opaque ids instead. `normalizers`
maps a key to its identity normalizer, pinned by version. See [Defining a
vocabulary](#defining-a-vocabulary).

| Parameter | Default | Meaning |
|---|---|---|
| `name` | Required | The kind, e.g. `shop.part`. |
| `keys` | `()` | Key ClaimTypes by predicate, in key order. |
| `uniqueness` | `None` (`unique`) | `hint` admits a second holder of a key. |
| `minted` | `False` | Ids are minted; no keys. |
| `description` | `None` | What a Subject of the kind is. |
| `retire` | `False` | Retire the kind's SubjectKind. |
| `normalizers` | `None` | Key (predicate or last name) -> identity normalizer; unnamed keys take `none@1`. |

<a id="api-changesetdraft-submit"></a>

### `ChangeSetDraft.submit`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
submit(*, accept: Literal['if_allowed', 'never'] = 'if_allowed') -> Intent
```

Compiles and submits the whole set as one intent in one request. It lands when
the approval policy and the caller allow; `accept="never"` keeps the proposal.
`intent.outcome` says which; a refused set returns the same diagnostics
`prepare` reports (`print(intent)` shows them).

<a id="api-changesetdraft-prepare"></a>

### `ChangeSetDraft.prepare`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
prepare() -> Intent
```

Compile and preflight the whole changeset as one intent.

<a id="api-changesetdraft-merge"></a>

### `ChangeSetDraft.merge`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
merge(*others: ChangeSetDraft, rationale: str | None = None) -> ChangeSetDraft
```

Pure, non-mutating merge combining this draft's members with one or more `ChangeSetDraft` instances targeting the same instance and base coordinate. Deduplicates identical members, rejects conflicting payloads for the same semantic identity, and returns a single combined `ChangeSetDraft` suitable for one reviewed proposal (for example combining multiple `pipe.bind_line(...)` drafts).

<a id="api-changesetdraft-preview"></a>

### `ChangeSetDraft.preview`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
preview() -> DraftPreview
```

Runs unified single-pass local shape checks merged over referenced accepted shapes alongside daemon preflight without submitting a proposal, returning all graph, layout, protected-path, bounded-string/enum, derive-grade, ClaimType evidence admission, and server diagnostics together.

## Drafts, intents, proposals, and approvals

`ClaimDraft`, `ProcedureDraft`, `QueryDraft`, and `SubjectDraft` inherit
`prepare() -> Intent` and `submit(accept="if_allowed") -> Intent`. They expose `payload`, `reference_expectations`,
`program_stamp`, and `source_map` for inspection. `prepare()` performs server
compilation/preflight; `submit()` compiles and lands in one request when no
approval is required and the caller may activate. `intent.outcome` reports
`landed` with the accepted coordinate, `proposed` with the proposal ID,
typed stop reason and next step, or `refused` (`AuthoringRefused`, reason
`preflight_refused`, no proposal) when the payload failed preflight: running
preflight again changes nothing, so its next step is a revised payload
resubmitted to the same intent. `submit(accept="never")` keeps the proposal.
The daemon preflights once, and a refused intent carries the same `refused` and
`diagnostics` that `prepare()` reports; the program stamp is structured authoring provenance,
not retained executable Python source. `ClaimTypeDraft.propose(...)` is a direct
proposal helper and submits immediately; it is not a synonym for local staging. It
returns a `ClaimTypeProposal`: the plain `Proposal` handle and the typed
evidence-policy `lint` that `claim-type propose` serves for the same definition.

`Intent` and `Proposal` are obtained from SDK factories. `from_preflight` is an
advanced response adapter. Cached properties are not
automatic status polling. `Intent.path_to_acceptance` calls status.
A refused intent whose base the accepted head moved past advances to the head
on `prepare()` or `submit()` when it checks clean there; a payload fault stays
refused. `reprepare()` requires the same owning connection.

`Proposal.review()` returns an immutable process-local `ReviewedProposal`.
`approve(signer=..., reviewed=...)` checks exact proposal/candidate/session/instance
binding, obtains current governance/challenge data, signs locally, and submits
public approval; the approval that completes the candidate also activates it
unless `hold=True`. The approval is bound to the reviewed candidate: if
accepted state moved and the daemon proposed the change again at the head,
`approve` raises `cruxible.approval.reviewed_candidate_changed`, naming the
new proposal and whether its members are identical, and signs nothing; review
that proposal and approve it. The daemon's refusal arrives as a `CoreError`
(`cruxible_client.contracts.errors`) whose `error_code` is that code (not as an instance of the
`ReviewedCandidateChanged` contract class, so test `error_code`); its `repair`
is the review of the successor (`exc.repair.arguments["proposal_id"]`), and the
message ends with that call in SDK syntax. The replaced proposal then reads
`settled` with reason `superseded` and `superseded_by` naming its successor
(`cx.get(proposal_id)`, `cx.proposals()`). Every acceptance moves the head, so
with several proposals open, review each one after the one before it has
landed: a review taken earlier names a candidate the daemon has since replaced. A
`ProposalRecompiled` is returned only when every change is already live.
A daemon older than this client cannot bind an approval: `approve` raises
`cruxible.approval.reviewed_binding_unsupported` and signs nothing; upgrade
the daemon.
Activation
refuses `cruxible.approval.requirement_unsatisfied` until the approvals are
in, also when the base moved, and changes nothing; acting again on an accepted
proposal refuses `cruxible.proposal.already_accepted`. Approval and activation
receipts name the proposal a landed one replaces in `readmits`, and while
approvals remain the approval receipt names `required_signers` and
`eligible_signers`. A signer registered after the proposal's base cannot sign
the reviewed candidate: the daemon lands the proposal at the head, and
`approve` raises the same `cruxible.approval.reviewed_candidate_changed` naming
the landed proposal to review and approve instead (a caller without approval rights gets
`ApprovalSignerAfterBase`, `cruxible.approval.signer_after_base`, whose repair
is the author's readmit). Approve, activate, readmit, reject and withdraw need a named principal: a connection that names none
refuses `cruxible.identity.principal_unconfigured`. The review token's
`.details` returns a fresh copy. The token is not proof a
human read it. A new process must review again. Wait methods return the last
observed status at timeout; they do not throw a synthetic failure or retry writes.

<a id="api-claimdraft"></a>

## `ClaimDraft`

Import: `cruxible_client.authoring.sdk.ClaimDraft`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

| Field | Type | Default / construction |
|---|---|---|
| `payload` | `ClaimAuthoringPayload \| ProcedureAuthoringPayload \| SubjectAuthoringPayload \| ChangeSetAuthoringPayload \| QueryDefinitionAuthoringPayload` | `Required` |
| `reference_expectations` | `tuple[AuthoringReferenceExpectation, ...]` | `Required` |
| `program_stamp` | `AuthoringProgramStamp` | `Required` |
| `source_map` | `DiagnosticSourceMap` | `Required` |

<a id="api-claimdraft-derived-by"></a>

### `ClaimDraft.derived_by`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
derived_by(derivation: object) -> ClaimDraft
```

<a id="api-proceduredraft"></a>

## `ProcedureDraft`

Import: `cruxible_client.authoring.sdk.ProcedureDraft`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

| Field | Type | Default / construction |
|---|---|---|
| `payload` | `ClaimAuthoringPayload \| ProcedureAuthoringPayload \| SubjectAuthoringPayload \| ChangeSetAuthoringPayload \| QueryDefinitionAuthoringPayload` | `Required` |
| `reference_expectations` | `tuple[AuthoringReferenceExpectation, ...]` | `Required` |
| `program_stamp` | `AuthoringProgramStamp` | `Required` |
| `source_map` | `DiagnosticSourceMap` | `Required` |

<a id="api-querydraft"></a>

## `QueryDraft`

Import: `cruxible_client.authoring.sdk.QueryDraft`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

| Field | Type | Default / construction |
|---|---|---|
| `payload` | `ClaimAuthoringPayload \| ProcedureAuthoringPayload \| SubjectAuthoringPayload \| ChangeSetAuthoringPayload \| QueryDefinitionAuthoringPayload` | `Required` |
| `reference_expectations` | `tuple[AuthoringReferenceExpectation, ...]` | `Required` |
| `program_stamp` | `AuthoringProgramStamp` | `Required` |
| `source_map` | `DiagnosticSourceMap` | `Required` |

<a id="api-subjectdraft"></a>

## `SubjectDraft`

Import: `cruxible_client.authoring.sdk.SubjectDraft`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

| Field | Type | Default / construction |
|---|---|---|
| `payload` | `ClaimAuthoringPayload \| ProcedureAuthoringPayload \| SubjectAuthoringPayload \| ChangeSetAuthoringPayload \| QueryDefinitionAuthoringPayload` | `Required` |
| `reference_expectations` | `tuple[AuthoringReferenceExpectation, ...]` | `Required` |
| `program_stamp` | `AuthoringProgramStamp` | `Required` |
| `source_map` | `DiagnosticSourceMap` | `Required` |
| `shell` | `SubjectShell` | `Required` |

<a id="api-subjectdraft-address"></a>

### `SubjectDraft.address`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
address: str
```

<a id="api-claimtypedraft"></a>

## `ClaimTypeDraft`

Import: `cruxible_client.authoring.sdk.ClaimTypeDraft`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

| Field | Type | Default / construction |
|---|---|---|
| `definition` | `ClaimType` | `Required` |

<a id="api-claimtypedraft-predicate"></a>

### `ClaimTypeDraft.predicate`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
predicate: str
```

<a id="api-claimtypedraft-propose"></a>

### `ClaimTypeDraft.propose`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
propose(*, proposal_name: str) -> ClaimTypeProposal
```

Returns the proposal handle (`.proposal`) and its typed lint (`.lint`, an
`api.ClaimTypeProposalLint` whose `warnings` are `ClaimTypeLintWarning`s).

<a id="api-intent"></a>

## `Intent`

Import: `cruxible_client.authoring.sdk.Intent`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

`print(intent)` shows its state, proposal and outcome and, when refused, each
diagnostic with its repair; `repr()` stays one line. A `WriteOutcome` and an
`intent.outcome` print as the CLI prints them, through
`contracts.text_display`. Every SDK result that prints as CLI text (write
outcomes, landings, orient, next pages, get cards, proposal reviews, vocabulary
results, inbox items and dispositions, Line enablements, Runbook previews and
runs, proposal pages, whoami, kit status, and approval and activation receipts)
has a `repr()` of that text's first line (a proposal page's counts it);
`model_dump()` (or the result's fields) is the model.

<a id="api-intent-from-preflight"></a>

### `Intent.from_preflight`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
from_preflight(
    cx: Cruxible,
    draft: _IntentDraft,
    result: api.AuthoringPreflightResult,
) -> Intent
```

<a id="api-intent-intent-id"></a>

### `Intent.intent_id`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
intent_id: str
```

<a id="api-intent-revision"></a>

### `Intent.revision`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
revision: int
```

<a id="api-intent-refused"></a>

### `Intent.refused`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
refused: bool
```

<a id="api-intent-lint"></a>

### `Intent.lint`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
lint: api.ClaimTypeProposalLint | None
```

<a id="api-intent-warnings"></a>

### `Intent.warnings`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
warnings: tuple[api.ClaimTypeLintWarning, ...]
```

<a id="api-intent-resolved-trigger-contracts"></a>

### `Intent.resolved_trigger_contracts`

```python
@property
def resolved_trigger_contracts(self) -> tuple[ResolvedTriggerCaptureContract, ...]
```

Contract identities and digests resolved by the last prepare, one row per
Capture-based Trigger. Next: inspect each `event`, then `intent.submit()`.

<a id="api-intent-diagnostics"></a>

### `Intent.diagnostics`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
diagnostics: tuple[Diagnostic, ...]
```

<a id="api-intent-path-to-acceptance"></a>

### `Intent.path_to_acceptance`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
path_to_acceptance: tuple[dict[str, object], ...]
```

<a id="api-intent-proposal"></a>

### `Intent.proposal`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
proposal: Proposal | None
```

Last observed proposal identity, without a server read.

Populated by resume_intent(), submit() or status(); None means no proposal was observed
for this local intent revision. Call status() for fresh server state.
This handle is not review, approval, or proof of activation eligibility.

<a id="api-intent-prepare"></a>

### `Intent.prepare`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
prepare() -> Intent
```

<a id="api-intent-reprepare"></a>

### `Intent.reprepare`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
reprepare(*, draft: ClaimDraft | ProcedureDraft | SubjectDraft) -> Intent
```

<a id="api-intent-submit"></a>

### `Intent.submit`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
submit(*, accept: WriteAccept = "if_allowed") -> Intent
```

<a id="api-intent-status"></a>

### `Intent.status`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
status() -> api.CandidateStatusRecord
```

<a id="api-intent-wait-for-acceptance"></a>

### `Intent.wait_for_acceptance`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
wait_for_acceptance(*, timeout: Duration, poll_interval: Duration) -> api.CandidateStatusRecord
```

Polls `status()` until the intent is accepted, terminal or superseded, or
`timeout` passes, and returns the last status. `timeout` and `poll_interval`
(like `Cruxible.next`'s `expiring_within`) are `cruxible_client.Duration`
values, a whole number of microseconds: build one with `Duration.days(count=1)`,
`Duration.hours(count=1)` or `Duration.microseconds(count=5_000_000)` (five
seconds). A `datetime.timedelta` or an ISO 8601 string is not accepted.

<a id="api-proposal"></a>

## `Proposal`

Import: `cruxible_client.authoring.sdk.Proposal`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

`Proposal` reviews, approves, activates, readmits, rejects and withdraws. A
reviewer rejects another actor's proposal with `proposal.reject(reason)`, and
the proposal's own actor withdraws it with `proposal.withdraw(reason)` (the
CLI's `proposal reject` and `proposal withdraw`; the transport's
`CruxibleClient.reject_proposal` and `withdraw_proposal`). Each acts as the
principal the connection names: open the reviewer's connection with
`Cruxible.connect(principal_id="reviewer")`. With daemon auth off, a second
approver between agents is a convention, not a security boundary: any process
of the OS user can read both keys.

To approve with a key on disk, `cx.signer("reviewer")` opens that principal's
signer from its remembered settings (or `cx.signer("reviewer", key=FILE)`). To
open one by hand, use a `LocalEd25519ApprovalSigner` with the
principal's registered public key as `expected_public_key`: 64 hex characters,
as `cx.get("Principal:NAME").value.public_key` (or `cruxible get
Principal:NAME`) shows it. The `.pub` file next to a key, in OpenSSH form
(`ssh-ed25519 ...`), is not that form and is refused as a key that does not
match the principal.

<a id="api-proposal-review"></a>

### `Proposal.review`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
review() -> ReviewedProposal
```

Fetch an immutable full review; read it before approving. `print(review)`
shows what `cruxible proposal review` prints: each value change with what it
cites and the cited text, then one block per definition. `review.summary` is
that page as a `ProposalReviewSummary`, and `review.details` the full
candidate review.

<a id="api-proposal-activate"></a>

### `Proposal.activate`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
activate() -> api.ProposalActivationResult
```

Activates this proposal once its approvals are in: `Cruxible.activate` by handle.

<a id="api-proposal-readmit"></a>

### `Proposal.readmit`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
readmit(*, dry_run: bool | None=None, at: str | None=None) -> api.ProposalReadmitResult
```

Recompiles retained authoring/write or Procedure input at head (other origins readmit bytes) under a fresh proposal ID; review it normally. Activate and approve may return `ProposalRecompiled`, naming the new ID and `members_identical`; no approval carries. `changed_members` lists up to 50 sorted member paths with an `added`, `replaced`, or `removed` change; `changed_members_truncated` marks a longer list.

<a id="api-proposal-reject"></a>

### `Proposal.reject`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
reject(reason: str, *, dry_run: bool | None=None, at: str | None=None) -> api.ProposalRejectResult
```

A reviewer's terminal statement on another actor's open or stale proposal, with the reason its author reads: the proposal leaves the open inventory and every settlement door refuses it. Your own proposal you withdraw instead (the refusal says so). Needs graph write; `dry_run=True` checks it and records nothing. The author reads who rejected it, when and why as `closed_by`, `closed_at` and `closed_reason` on `cx.get(proposal_id)` (the reason whole) and on its `cx.proposals()` entry; a withdrawn proposal carries the same three, with its author as `closed_by`.

<a id="api-proposal-withdraw"></a>

### `Proposal.withdraw`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
withdraw(reason: str, *, dry_run: bool | None=None, at: str | None=None) -> api.ProposalWithdrawResult
```

Withdraws your own open or stale proposal: it will never be activated. Only its author withdraws it; anyone else is refused `cruxible.proposal.withdraw_not_author`, whose repair is `Proposal.reject`.

<a id="api-proposal-approve"></a>

### `Proposal.approve`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
approve(
    *, signer: ApprovalSigner, reviewed: ReviewedProposal, hold: bool = False
) -> api.ProposalApprovalResult
```

Sign this exact review with caller-configured custody. The approval that
completes the candidate activates it in the same call (`receipt.activation`)
when the caller may activate; `hold=True` signs only. `receipt.not_activated`
says why nothing activated, and while approvals remain `receipt.required_signers`
and `receipt.eligible_signers` say whose. When accepted state moved since the
review, or the signer was registered after the proposal's base, the daemon
proposes the change again at the head and `approve` raises a `CoreError` with
`error_code` `cruxible.approval.reviewed_candidate_changed` naming that
proposal; nothing is signed: review and approve that one. A review from another
session, instance or proposal raises `ApprovalReviewMismatch` before anything
is sent. Under independent approval the proposal's own author is refused
`cruxible.approval.creator_forbidden`; the reviewer approves on its own
connection:

```python
rx = Cruxible.connect(principal_id="reviewer")
proposal = rx.proposal(proposal_id)
review = proposal.review()
print(review)
receipt = proposal.approve(signer=rx.signer(), reviewed=review)
print(receipt)
# approved sha256:97566939... by reviewer
# activated sha256:97566939... by reviewer: accepted at cb7b7f086789
```

<a id="api-prediction"></a>

## `Prediction`

Import: `cruxible_client.authoring.sdk.Prediction`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

| Field | Type | Default / construction |
|---|---|---|
| `contract_identity` | `str` | `Required` |
| `contract_digest` | `str` | `Required` |
| `intent_id` | `str` | `Required` |
| `proposal_id` | `str` | `Required` |

<a id="api-prediction-proposal"></a>

### `Prediction.proposal`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
proposal: Proposal
```

<a id="api-predictionsettlement"></a>

## `PredictionSettlement`

Import: `cruxible_client.authoring.sdk.PredictionSettlement`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

| Field | Type | Default / construction |
|---|---|---|
| `prediction_id` | `str` | `Required` |
| `outcome` | `bool` | `Required` |
| `relation` | `dict[str, object]` | `Required` |

<a id="api-claimview"></a>

## `ClaimView`

Import: `cruxible_client.authoring.sdk.ClaimView`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

| Field | Type | Default / construction |
|---|---|---|
| `claim_id` | `str` | `Required` |
| `revision` | `int` | `Required` |
| `subject` | `str` | `Required` |
| `predicate` | `str` | `Required` |
| `qualifier` | `str \| None` | `Required` |
| `role` | `str` | `Required` |
| `object_kind` | `str` | `Required` |
| `value` | `object` | `Required` |
| `lifecycle_state` | `str` | `Required` |
| `verdict` | `str` | `Required` |
| `captures` | `tuple[CaptureRef, ...]` | `Required` |

`claim_id` is the qualified `Claim:CLM-...`; the `claim` property is the bare
`CLM-...` that `QueryClaimValue.claim`, query Claim cells and the keys of
`read_whole_many` use, so a view and a value join on `view.claim == item.claim`.

<a id="api-knowledgecard"></a>

## `KnowledgeCard`

Import: `cruxible_client.authoring.sdk.KnowledgeCard`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

| Field | Type | Default / construction |
|---|---|---|
| `kind` | `RefKind` | `Required` |
| `identity` | `str` | `Required` |
| `coordinate` | `AcceptedCoordinate` | `Required` |
| `value` | `object` | `Required` |

<a id="api-knowledgecard-ref"></a>

### `KnowledgeCard.ref`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
ref: TypedRef
```

<a id="api-nextpage"></a>

## `NextPage`

Import: `cruxible_client.authoring.sdk.NextPage`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

| Field | Type | Default / construction |
|---|---|---|
| `coordinate` | `AcceptedCoordinate` | `Required` |
| `evaluation_time` | `str` | `Required` |
| `items` | `tuple[api.NextItem, ...]` | `Required` |
| `result_digest` | `str` | `Required` |
| `observed_domains` | `tuple[str, ...]` | `Required` |
| `unobserved_domains` | `tuple[str, ...]` | `Required` |
| `status` | `NextStatus` | `Required` |
| `attestation_head_digest` | `str \| None` | `None` |
| `unobserved` | `tuple[str, ...]` | `()` |

No row is left out for this caller: a row or nested finding whose repair this caller cannot perform stays in `items` with `repair` withheld and `repair_requires` naming the tool, the tier and why; a status facet in the same position carries `repair_hidden: true`. `status.held` counts the rows an `unsure` attestation holds.

<a id="api-nextpage-iter"></a>

### `NextPage.__iter__`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
__iter__()
```

<a id="api-measurementoutcome"></a>

## `MeasurementOutcome`

Import: `cruxible_client.authoring.sdk.MeasurementOutcome`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

| Field | Type | Default / construction |
|---|---|---|
| `measurement_name` | `str` | `Required` |
| `status` | `str` | `Required` |
| `reading_status` | `str` | `Required` |
| `verdict` | `str \| None` | `Required` |
| `resolution_id` | `str \| None` | `Required` |
| `reading_id` | `str \| None` | `Required` |
| `detail` | `str \| None` | `Required` |
| `raw` | `api.ProcedureMeasurementRow` | `Required` |

<a id="api-measurementbatch"></a>

## `MeasurementBatch`

Import: `cruxible_client.authoring.sdk.MeasurementBatch`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

| Field | Type | Default / construction |
|---|---|---|
| `run_id` | `str \| None` | `Required` |
| `activation_coordinate` | `AcceptedCoordinate` | `Required` |
| `observation_coordinate` | `AcceptedCoordinate` | `Required` |
| `observation_time` | `datetime` | `Required` |
| `outcomes` | `tuple[MeasurementOutcome, ...]` | `Required` |
| `raw` | `api.ProcedureMeasureResult` | `Required` |

<a id="api-measurementbatch-getitem"></a>

### `MeasurementBatch.__getitem__`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
__getitem__(measurement_name: str) -> MeasurementOutcome
```

<a id="api-reviewedproposal"></a>

## `ReviewedProposal`

Import: `cruxible_client.authoring.approval.ReviewedProposal`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/approval.py)

Use `Proposal.review()`; `.details` is a defensive copy of the exact review,
`.summary` the reviewer's view of the same candidate (its first page), and
`str()` that view as the CLI prints it.

| Field | Type | Default / construction |
|---|---|---|
| `proposal_id` | `str` | `Required` |
| `candidate_digest` | `str` | `Required` |

<a id="api-reviewedproposal-details"></a>

### `ReviewedProposal.details`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/approval.py)

```text
details: api.ProposalReview
summary: api.ProposalReviewSummary
```

<a id="api-authoring-sdk-carry"></a>

### `authoring.sdk.carry`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
carry(claim: str | ClaimRef) -> ClaimTypeSuccessionDependent
```

Carry one dependent to the successor by re-pinning it, unchanged.

Available when the dependent still says something true under the successor.
A successor that changes `object_kind` refuses this for a live Claim: its
object no longer says what the ClaimType now means.

| Parameter | Default | Meaning |
|---|---|---|
| `claim` | Required | Claim ID or typed ClaimRef; typed refs also assert their observed coordinate. |

<a id="api-authoring-sdk-rescind"></a>

### `authoring.sdk.rescind`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
rescind(claim: str | ClaimRef) -> ClaimTypeSuccessionDependent
```

Tombstone one dependent because it should never have been stated.

The tombstone keeps the exact statement it was accepted with, under the
vocabulary it was accepted under -- that is what makes the record readable
after the vocabulary moves, rather than silently rewritten.

| Parameter | Default | Meaning |
|---|---|---|
| `claim` | Required | Claim ID or typed ClaimRef; typed refs also assert their observed coordinate. |

<a id="api-authoring-sdk-retire"></a>

### `authoring.sdk.retire`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
retire(
    claim: str | ClaimRef,
    *,
    reason: ClaimRetirementReason,
    effective_until: datetime | None = None,
) -> ClaimTypeSuccessionDependent
```

Retire one dependent with an attributed reason as the succession lands.

| Parameter | Default | Meaning |
|---|---|---|
| `claim` | Required | Claim ID or typed ClaimRef; typed refs also assert their observed coordinate. |
| `reason` | Required | Attributed reason for refusal, retirement, or operational action as specified by the API. |
| `effective_until` | `None` | Optional effective-end instant for retirement. |

<a id="api-authoring-sdk-re-author"></a>

### `authoring.sdk.re_author`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
re_author(claim: str | ClaimRef, *, with_: str | ClaimRef | None=None) -> ClaimTypeSuccessionDependent
```

Say this dependent again, under the successor, as a sibling Claim member.

The sibling revises this same Claim -- a re-authoring keeps the identity,
the subject, the predicate and the exact predecessor digest of what it
re-states -- so `with_` is only ever an explicit spelling of what `claim`
already says, and `re_author(claim)` alone is complete.

| Parameter | Default | Meaning |
|---|---|---|
| `claim` | Required | Claim ID or typed ClaimRef; typed refs also assert their observed coordinate. |
| `with_` | `None` | Value required by the declared type; see operation semantics below. |

## World and typed values

A host `World` is a coordinate-bound read facade over accepted ClaimTypes and
Subjects. `world.<kind>[id]` names a Subject; Subject field access returns tuples
of live Claim contenders. There is no `.one()`, `resolved(...)`, or `state_input`
in this implemented surface. Cardinality-one metadata does not select a scalar.
Missing Subjects raise `AbsentSubject`; ambiguous names and unavailable fields
raise explicit structure/attribute errors. Index/full-name forms disambiguate
Python keyword and member collisions.

| Expression | Result |
|---|---|
| `world.kind("security.asset")` | KindNamespace, including collision-safe lookup |
| `world.security.asset["gateway"]` | WorldSubject at this coordinate |
| `subject["security.asset.release"]` | Live Claim tuple for one full predicate |
| `subject.release` | Same selection if the leaf is unambiguous |
| `subject.claims` | Live Claim tuple across the Subject’s predicates |
| `world.claim_type("security.asset.status")` | WorldClaimType |
| `claim_type("active")` or `claim_type.active` | Predicate-bound LiteralValue, validated locally |
| `claim_type.as_kind` | KindNamespace when a predicate name is also a Subject kind |
| `kind.define(<key>, <field>=...)` | WorldNewSubject: a draft of a new Subject by its key (as the kind's SubjectKind names it: one value, each composite part by leaf, or none when minted); `.set`/`.add` record on the draft and return it (both `d.set(...)` and `d = d.set(...)` keep every change; `based_on=` pins Claims); nothing is sent until `world.write(...)` or `draft.write(...)` |
| `subject.edit().set(...)` | WorldSubjectEdit: `set`/`add`/`retire` changes to an accepted Subject, sent later; `subject.edit(field=...)` sets at once |
| `world.section(file, heading=..., body=...)` | A section authored and cited by one write (`evidence=`) |
| `world.write(*drafts, *edits, because=...)` | One change set: each draft is a `create` change, named by a label from the others, in any order; after acceptance `draft.address` is the id core assigned |
| `kind.where(state="open", count__gt=3)` | CompactQuery; `.select(...)`, `.order_by(...)`, `.limit(n)`, `.run()` or iterate every page |
| `world.stub()` | Generated type-stub source for this vocabulary |

`kind[id]` (and `id in kind`) resolves just that kind's requested ID, alias,
or single-key spelling through the daemon and caches the result at the World's
coordinate. These typed lookups use an explicit `Subject:` reference (including
aliases and keys ending in `.json`) through the SDK-internal batch reader,
which disables whole-instance nearest-name suggestions for these lookups, so a
first miss also reads only the identity indexes. Ordinary
`cx.get` calls retain their suggestions. Repeated spellings and the resolved
canonical ID share a handle.
Missing or retired Subjects raise `AbsentSubject` on indexing and answer false
for membership; an ambiguous alias or key keeps the daemon's refusal.
Iteration, `len(kind)`, `kind.subject_ids`, and `dir(kind)` load every live Subject
of that kind on demand, paging past server caps without listing other kinds.
Aliases and keys do not add entries to that canonical inventory.

`prefetch` installs only complete bounded selections. An exhausted budget,
invalid coordinate, duplicate row, or non-advancing continuation refuses before
a partial cache is installed. Current `ClaimView.value` is annotated `object`;
the constrained vocabulary and daemon checks are stronger than that annotation.
Generated stubs expose declared names and Claim tuples; they do not provide
the proposed typed Procedure field-selection wrapper.

<a id="api-world"></a>

## Primary typed surface (`Cruxible`, `Subject`, `Tx`)

The concise one-page guide lives in `packages/cruxible-client/README.md` (`python-sdk.md` when bundled). Low-level authoring, DAG, pipeline, kit, source, attestation, signing, and contract APIs are re-exported from `cruxible_client.advanced`.

### `Cruxible.tx`

`tx(*, because: str, dry_run: bool = False, accept: Literal["if_allowed", "never"] = "if_allowed", at: AcceptedCoordinate | str | None = None) -> Tx`

Opens an atomic transaction context manager that submits staged definitions, Claims, notes, and gates in a single proposal.

### `Cruxible.stub`

`stub() -> str`

Returns the rendered `.cruxible/schema.py` source text containing plain typed `Subject` subclasses, `*Patch` `TypedDict`s, and `*Row` `TypedDict`s for the accepted vocabulary (use `cruxible stub --out .cruxible/schema.py` to write from the CLI).

### `Cruxible.list`

`list(model: type[S], *, where: Sequence[Mapping[str, Any]] = (), limit: int = 200, at: AcceptedCoordinate | str | None = None, **filters: Any) -> list[S]`

Reads Subjects of `model`'s kind as plain typed `Subject` instances.

### `PipelineDraft.test`

`test(fn: Callable[..., Any] | None = None, /, **inputs: Any) -> tuple[dict[str, list[dict[str, Any]]] | None, GateOutcome]`

Runs a plain pipeline reducer locally against synthetic `inputs`, validates record-set names, key presence, field names, `many` lists, and `EnumType` members, and maps declared `Declined` refusals (`raise decline(...)`) to `GateOutcome(status="review_required")`.

### `Cruxible.target`

`target(subject_kind: str | type[Subject], *, fields: Sequence[str], create: Literal["never", "if_absent"] = "if_absent", records_name: str | None = None, key_fields: Mapping[str, str] | None = None) -> PipelineTarget`

Builds a frozen `PipelineTarget` for an accepted `SubjectKind` or `Subject` subclass.

### `KnowledgeCard.claims`

`claims(predicate: str | None = None) -> tuple[ClaimView, ...]`

Reads live `ClaimView` records for a Subject card at its exact coordinate via `read_claim_batch`.

## `Tx`

### `Tx.schema`

`schema(*models: type[Subject]) -> Tx` - stage `SubjectKind` and `ClaimType` definitions in the same atomic proposal as value writes (`T-S3`).

### `Tx.add_definitions`

`add_definitions(*members: ChangeSetMemberInput) -> Tx` - append low-level definition members into this atomic transaction.

### `Tx.put`

`put(record: S, *, cite=None, based_on=None, role=None) -> Ref[S]` - create or replace all fields of a typed `Subject` record.

### `Tx.update`

`update(model: type[S], subject_id: str | Ref[S], patch: Mapping[str, Any] | None = None, /, *, cite=None, based_on=None, role=None, **fields: Any) -> Ref[S]` - partially patch selected fields on an existing typed `Subject` (only supplied fields change).

### `Tx.retire`

`retire(model: type[Subject] | str, subject_id: str | Ref[Any], *, field: str | None = None, reason: WriteRetireReason = "was-rescinded", with_claims: bool = True, cite=None) -> Tx` - retire a Subject or one field slot.

### `Tx.rebind`

`rebind(target=None, *, citation=None, file=None, section=None, snapshot=None, snapshot_id=None, snapshot_section=None, snapshot_replace=False, capture=None, from_capture=None, cite=None) -> Tx` - re-cite one or more live Claims (accepting `cite=` or explicit `file=`/`section=`/`snapshot=`/`capture=`) atomically inside a single proposal.

### `Tx.repin`

`repin(targets=None, *, all_stale=False, from_upstream=None, allow_value_changed=False) -> Tx` - refresh stale upstream dependency pins (`RepinChange`) atomically inside a single proposal. Auto-observes required workspace sources when the daemon requests `required_workspace_sources`.

### `Tx.put_raw`

`put_raw(kind: str, subject_id: str | None = None, fields: Mapping[str, Any] | None = None, *, cite=None, based_on=None, role=None, create_key=None, **extra_fields: Any) -> Ref[Any]` - dynamic escape hatch for writing untyped Subjects.

### `Tx.update_raw`

`update_raw(kind: str, subject_id: str | Ref[Any], fields: Mapping[str, Any] | None = None, *, cite=None, based_on=None, role=None, **extra_fields: Any) -> Ref[Any]` - dynamic escape hatch for patching untyped Subjects.

### `Tx.stage`

`stage(pipeline: Any, *, bindings=None, provider=None, operation=None, parameters=None, mandate=None, allow_create=None, expires=None, expires_at=None, schedule=None, carry_lines=True, renew_mandate=False, line_name=None, mandate_name=None, trigger_name=None, findings=None) -> Tx` - register or succeed a `PipelineDraft` (enforcing originating-instance binding and stale-preview checks at both `stage()` and `commit()`). On first registration, omitting Line options registers only the Procedure; passing Line/Mandate/Trigger options requires `provider=` or `bindings=`. On succession a carried Line keeps its fitting provider build and operation. Pass `provider=` to switch builds. Carried Mandates default to `propose`. Explicitly renew a targeted settle Mandate in the same proposal with `renew_mandate=True` and `expires=` or `expires_at=`. Use `mandate="none"` to retire active Mandates and `line_name=` to scope overrides to one Line.

### `Tx.renew_mandate`

`renew_mandate(mandate_name: str, *, line_name=None, preserve_scope=True, expires=None, expires_at=None, valid_from=None, grants=None, scope=None, subject_creation=None, allow_create=None, subjects=None, suspended=None) -> Tx` - renew an accepted `ProcedureMandate` in place inside this atomic transaction (requires explicit `expires=` or `expires_at=`). After a Line move, `grants="settle"` restores its previous settle scope under the usual approval policy. For a propose Mandate with no previous settle scope, supply `scope=` with the authorized `MandateScopeAuthoring` entries.

### `Tx.retire_mandate`

`retire_mandate(mandate_name: str) -> Tx` - retire an accepted `ProcedureMandate` inside this atomic transaction.

### `Tx.note`

`note(file: str, *, text: str, about: Sequence[str | Ref[Any]], heading: str | None = None, under: str | tuple[str, ...] | None = None) -> Tx` - append a Markdown section and link it `about` Subjects atomically.

### `Tx.commit`

`commit() -> TxReceipt` - submit staged definitions, value changes, notes, and pipelines as one atomic proposal (called automatically on normal `__exit__`).

## `Subject`

### `Subject.subject_kind`, `Subject.subject_fields`, and `Subject.key_fields`

Class methods returning the canonical kind string, field metadata mapping, and key field tuple for a `Subject` subclass.

### `Subject.ref` and `Subject.ref_for`

`instance.ref` and `Model.ref_for(subject_id)` return a bare canonical covariant `Ref[S]` (`"ns.kind/id"`).

### `Subject.proof`, `Subject.claims`, and `Subject.conflicts`

Opt-in provenance on hydrated `Subject` instances: `.proof(field)` returns the winning `ClaimView`, `.claims(field=None)` returns all live `ClaimView`s, and `.conflicts()` returns fields with 2+ live contending Claims.

### `Subject.emit`

`Model.emit(cx, *, fields, create="if_absent", records_name=None, key_fields=None) -> PipelineTarget` - build a `PipelineTarget` directly from a `Subject` subclass.

### `Subject.to_dict`

`instance.to_dict() -> dict[str, Any]` - serialize plain scalar/list/canonical-ref field values into a dict.

### Reference and value construction

Reference dataclasses are frozen data carrying address and coordinate, not
authority. Pending refs are meaningful within the changeset that defines them.
CaptureRef additionally preserves citation role; copied/legacy evidence cannot
be upgraded by passing it as independent support. `CaptureView.ref` requires a
verified capture; `.content` (aliased as `.raw_bytes`) requires verified available
body bytes. `.text` (UTF-8 property) and `.decode(encoding)` can raise decoding
errors; `.json()` can raise JSON decoding errors.

`ExactContent` is retired and refuses with `ExactContentTypeError`. Prose lives
in Documents; cite a Document section. `Duration` uses nonnegative integer microseconds and
rejects booleans. EffectivePeriod normalizes UTC and requires end > start when
both are supplied. AccessProfile requires a canonical nonblank ID and sorted,
unique classes. Enum values below are the actual accepted SDK spellings.

<a id="api-typedref"></a>

## `TypedRef`

Import: `cruxible_client.authoring.sdk_types.TypedRef`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

<a id="api-typedref-kind"></a>

### `TypedRef.kind`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

```text
kind: RefKind
```

<a id="api-typedref-address"></a>

### `TypedRef.address`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

```text
address: str
```

<a id="api-typedref-coordinate"></a>

### `TypedRef.coordinate`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

```text
coordinate: AcceptedCoordinate
```

<a id="api-subjectref"></a>

## `SubjectRef`

Import: `cruxible_client.authoring.sdk_types.SubjectRef`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Field | Type | Default / construction |
|---|---|---|
| `address` | `str` | `Required` |
| `coordinate` | `AcceptedCoordinate` | `Required` |
| `kind` | `ClassVar[RefKind]` | `RefKind.SUBJECT` |

<a id="api-claimtyperef"></a>

## `ClaimTypeRef`

Import: `cruxible_client.authoring.sdk_types.ClaimTypeRef`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Field | Type | Default / construction |
|---|---|---|
| `address` | `str` | `Required` |
| `coordinate` | `AcceptedCoordinate` | `Required` |
| `kind` | `ClassVar[RefKind]` | `RefKind.CLAIM_TYPE` |

<a id="api-claimref"></a>

## `ClaimRef`

Import: `cruxible_client.authoring.sdk_types.ClaimRef`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Field | Type | Default / construction |
|---|---|---|
| `address` | `str` | `Required` |
| `coordinate` | `AcceptedCoordinate` | `Required` |
| `kind` | `ClassVar[RefKind]` | `RefKind.CLAIM` |

<a id="api-procedureref"></a>

## `ProcedureRef`

Import: `cruxible_client.authoring.sdk_types.ProcedureRef`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Field | Type | Default / construction |
|---|---|---|
| `address` | `str` | `Required` |
| `coordinate` | `AcceptedCoordinate` | `Required` |
| `kind` | `ClassVar[RefKind]` | `RefKind.PROCEDURE` |

<a id="api-queryref"></a>

## `QueryRef`

Import: `cruxible_client.authoring.sdk_types.QueryRef`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Field | Type | Default / construction |
|---|---|---|
| `address` | `str` | `Required` |
| `coordinate` | `AcceptedCoordinate` | `Required` |
| `kind` | `ClassVar[RefKind]` | `RefKind.QUERY` |

<a id="api-sourceref"></a>

## `SourceRef`

Import: `cruxible_client.authoring.sdk_types.SourceRef`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Field | Type | Default / construction |
|---|---|---|
| `address` | `str` | `Required` |
| `coordinate` | `AcceptedCoordinate` | `Required` |
| `kind` | `ClassVar[RefKind]` | `RefKind.SOURCE` |

<a id="api-slotref"></a>

## `SlotRef`

One field of one Subject: the slot a single-value Claim fills, which
`Cruxible.retire` and `WriteBatch.retire` take to end the Claim in it.

Import: `cruxible_client.SlotRef` (defined in `cruxible_client.contracts.write`). [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py)

| Field | Type | Default / construction |
|---|---|---|
| `subject` | `str \| None` | `None` (a write batch's default subject) |
| `field` | `str` | `Required` |
| `value` | `bool \| int \| str \| None` | `None` |

<a id="api-pendingsubjectref"></a>

## `PendingSubjectRef`

Import: `cruxible_client.authoring.sdk_types.PendingSubjectRef`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Field | Type | Default / construction |
|---|---|---|
| `address` | `str` | `Required` |
| `coordinate` | `AcceptedCoordinate` | `Required` |
| `kind` | `ClassVar[RefKind]` | `RefKind.SUBJECT` |
| `creation` | `str \| None` | `None` |

<a id="api-subjectkeyreference"></a>

## `SubjectKeyReference`

Import: `cruxible_client.contracts.subject_kinds.SubjectKeyReference`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/subject_kinds.py)

A Subject named by its kind's key, as a Claim's `subject=` or a Subject-valued
`value=`: core resolves it when the set is lowered, to the Subject a
`new_subject` of the same set creates with that key, else to the one live
holder (none refuses `key_missing`, several `key_ambiguous`). No id is
predicted, composite keys included.

For a one-key kind, use `SubjectKeyReference(subject_kind="sec.package",
key="Demo")`. A composite kind requires a mapping such as
`key={"release": "R1", "cve": "CVE-2021-44228"}`; a bare value refuses with
a repair naming every part. Bare references expand to the existing mapping
before intent identities and digests are computed, and key values use the
same declared canonical forms as mapping references.

| Field | Type | Default / construction |
|---|---|---|
| `subject_kind` | `str` | `Required` |
| `key` | `dict[str, str \| int \| bool] \| str \| int \| bool` | `Required` (bare value for a one-key kind; mapping for composite keys) |

<a id="api-pendingclaimtyperef"></a>

## `PendingClaimTypeRef`

Import: `cruxible_client.authoring.sdk_types.PendingClaimTypeRef`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Field | Type | Default / construction |
|---|---|---|
| `address` | `str` | `Required` |
| `coordinate` | `AcceptedCoordinate` | `Required` |
| `kind` | `ClassVar[RefKind]` | `RefKind.CLAIM_TYPE` |
| `value_type` | `FieldType` | `Required` |

<a id="api-captureref"></a>

## `CaptureRef`

Import: `cruxible_client.authoring.sdk_types.CaptureRef`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Field | Type | Default / construction |
|---|---|---|
| `capture_digest` | `str` | `Required` |
| `contract_address` | `str` | `Required` |
| `coordinate` | `AcceptedCoordinate` | `Required` |
| `citation_role` | `Literal['evidence', 'copy', 'legacy']` | `Required` |

<a id="api-captureview"></a>

## `CaptureView`

Import: `cruxible_client.authoring.sdk_types.CaptureView`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Field | Type | Default / construction |
|---|---|---|
| `result` | `CaptureRead` | `Required` |

<a id="api-captureview-ref"></a>

### `CaptureView.ref`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

```text
ref: CaptureRef
```

<a id="api-captureview-content"></a>

### `CaptureView.content`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

```text
content: bytes
```

<a id="api-captureview-text"></a>

### `CaptureView.text`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

```text
text(encoding: str='utf-8') -> str
```

<a id="api-captureview-json"></a>

### `CaptureView.json`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

```text
json() -> object
```

<a id="api-literalvalue"></a>

## `LiteralValue`

Import: `cruxible_client.authoring.sdk_types.LiteralValue`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Field | Type | Default / construction |
|---|---|---|
| `predicate` | `str` | `Required` |
| `value` | `CanonicalValue` | `Required` |
| `coordinate` | `AcceptedCoordinate` | `Required` |

<a id="api-exactcontent"></a>

## `ExactContent`

Retired. Prose lives in Documents; cite a Document section.

Import: `cruxible_client.authoring.sdk_types.ExactContent`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Field | Type | Default / construction |
|---|---|---|
| `content` | `bytes` | `Required` |

<a id="api-duration"></a>

## `Duration`

Import: `cruxible_client.authoring.sdk_types.Duration`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Field | Type | Default / construction |
|---|---|---|
| `value` | `int` | `Required` |

<a id="api-duration-days"></a>

### `Duration.days`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

```text
days(*, count: int) -> Duration
```

<a id="api-duration-hours"></a>

### `Duration.hours`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

```text
hours(*, count: int) -> Duration
```

<a id="api-duration-microseconds"></a>

### `Duration.microseconds`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

```text
microseconds(*, count: int) -> Duration
```

<a id="api-duration-model-dump"></a>

### `Duration.model_dump`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

```text
model_dump() -> dict[str, object]
```

<a id="api-effectiveperiod"></a>

## `EffectivePeriod`

Import: `cruxible_client.authoring.sdk_types.EffectivePeriod`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Field | Type | Default / construction |
|---|---|---|
| `starts_at` | `datetime \| None` | `Required` |
| `ends_at` | `datetime \| None` | `Required` |

<a id="api-accessprofile"></a>

## `AccessProfile`

Import: `cruxible_client.authoring.sdk_types.AccessProfile`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Field | Type | Default / construction |
|---|---|---|
| `profile_id` | `str` | `Required` |
| `permitted_access_classes` | `tuple[str, ...]` | `Required` |
| `disclose_restricted_existence` | `bool` | `Required` |

<a id="api-accessprofile-model-dump"></a>

### `AccessProfile.model_dump`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

```text
model_dump() -> dict[str, object]
```

<a id="api-refkind"></a>

## `RefKind`

Import: `cruxible_client.authoring.sdk_types.RefKind`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Member | Value |
|---|---|
| `SUBJECT` | `'subject'` |
| `CLAIM_TYPE` | `'claim_type'` |
| `CLAIM` | `'claim'` |
| `PROCEDURE` | `'procedure'` |
| `QUERY` | `'query'` |
| `SOURCE` | `'source'` |
| `DOCUMENT` | `'document'` |
| `CAPTURE_CONTRACT` | `'capture_contract'` |
| `PROPOSAL` | `'proposal'` |
| `LINE` | `'line'` |
| `CAPTURE` | `'capture'` |
| `RESOLUTION_CONTRACT` | `'resolution_contract'` |
| `MANDATE` | `'mandate'` |
| `PROCEDURE_RUN` | `'procedure_run'` |
| `TRIGGER` | `'trigger'` |
| `BLUEPRINT` | `'blueprint'` |
| `PRINCIPAL` | `'principal'` |
| `APPROVAL_POLICY` | `'approval_policy'` |
| `PROCEDURE_RUNTIME_POLICY` | `'procedure_runtime_policy'` |
| `SOURCE_ACQUISITION_POLICY` | `'source_acquisition_policy'` |
| `PROVIDER_INTERFACE` | `'provider_interface'` |
| `PROVIDER` | `'provider'` |

<a id="api-claimrole"></a>

## `ClaimRole`

Import: `cruxible_client.authoring.sdk_types.ClaimRole`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Member | Value |
|---|---|
| `NORMATIVE` | `'normative'` |
| `OBSERVATION` | `'observation'` |
| `ENVIRONMENT_BINDING` | `'environment_binding'` |
| `DERIVATION` | `'derivation'` |

<a id="api-disposition"></a>

## `Disposition`

Import: `cruxible_client.authoring.sdk_types.Disposition`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Member | Value |
|---|---|
| `NOT_TESTED` | `'not_tested'` |
| `SUPPORT` | `'support'` |
| `CONTRADICT` | `'contradict'` |
| `UNSURE` | `'unsure'` |

<a id="api-activationpolicy"></a>

## `ActivationPolicy`

Import: `cruxible_client.authoring.sdk_types.ActivationPolicy`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Member | Value |
|---|---|
| `DRAIN` | `'drain'` |
| `ABORT` | `'abort'` |
| `SNAPSHOT` | `'snapshot'` |
| `EPOCH_CHECK` | `'epoch-check'` |

<a id="api-cardinality"></a>

## `Cardinality`

Import: `cruxible_client.authoring.sdk_types.Cardinality`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Member | Value |
|---|---|
| `ONE` | `'one'` |
| `MANY` | `'many'` |

<a id="api-referentsensitivity"></a>

## `ReferentSensitivity`

Import: `cruxible_client.authoring.sdk_types.ReferentSensitivity`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Member | Value |
|---|---|
| `IDENTITY` | `'identity'` |
| `SHELL` | `'shell'` |

<a id="api-diagnostic"></a>

## `Diagnostic`

Import: `cruxible_client.authoring.sdk_types.Diagnostic`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Field | Type | Default / construction |
|---|---|---|
| `code` | `str` | `Required` |
| `stage` | `str` | `Required` |
| `offending_element` | `str` | `Required` |
| `message` | `str` | `Required` |
| `repair` | `tuple[object, ...]` | `Required` |
| `owner` | `str \| None` | `Required` |
| `disposition` | `str \| None` | `Required` |
| `call_site` | `CallSite \| None` | `Required` |

<a id="api-callsite"></a>

## `CallSite`

Import: `cruxible_client.authoring.sdk_types.CallSite`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Field | Type | Default / construction |
|---|---|---|
| `logical_file` | `str` | `Required` |
| `line` | `int` | `Required` |
| `column` | `int \| None` | `Required` |
| `expression` | `str \| None` | `Required` |

<a id="api-sourcemapentry"></a>

## `SourceMapEntry`

Import: `cruxible_client.authoring.sdk_types.SourceMapEntry`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py)

| Field | Type | Default / construction |
|---|---|---|
| `builder_path` | `str` | `Required` |
| `emitted_paths` | `tuple[str, ...]` | `Required` |
| `call_site` | `CallSite` | `Required` |

## Source selection

`cx.file(path)` selects only cataloged local files. FileSelector retains
the observed bytes; `.anchor(text)` requires exactly one occurrence and records
byte offsets. Missing, empty, or ambiguous anchors refuse.
Selectors do not silently reinterpret character indexes as byte indexes.
Selections overlapping a governed projection cannot be claimed as independent
evidence. `.observation()` produces the typed working observation for normal
authoring; it is not itself acceptance or evidence registration.

<a id="api-fileselector"></a>

## `FileSelector`

Import: `cruxible_client.authoring.selectors.FileSelector`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/selectors.py)

| Field | Type | Default / construction |
|---|---|---|
| `path` | `Path` | `Required` |
| `source_id` | `str` | `Required` |
| `content` | `bytes` | `Required` |

<a id="api-fileselector-anchor"></a>

### `FileSelector.anchor`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/selectors.py)

```text
anchor(text: str) -> EvidenceSelection
```

<a id="api-evidenceselection"></a>

## `EvidenceSelection`

Import: `cruxible_client.authoring.selectors.EvidenceSelection`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/selectors.py)

| Field | Type | Default / construction |
|---|---|---|
| `path` | `Path` | `Required` |
| `source_id` | `str` | `Required` |
| `content` | `bytes` | `Required` |
| `anchor_text` | `str` | `Required` |
| `start_byte` | `int` | `Required` |
| `end_byte` | `int` | `Required` |
| `section_path` | `tuple[str, ...] \| None` | `None` |

<a id="api-evidenceselection-observation"></a>

### `EvidenceSelection.observation`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/selectors.py)

```text
observation() -> WorkingSelectionObservation
```

<a id="api-workspacefiles"></a>

## `WorkspaceFiles`

Import: `cruxible_client.authoring.selectors.WorkspaceFiles`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/selectors.py)

<a id="api-workspacefiles-file-entries"></a>

### `WorkspaceFiles.file_entries`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/selectors.py)

```text
file_entries: tuple[FileCatalogEntry, ...]
```

<a id="api-workspacefiles-procedure-projection-entries"></a>

### `WorkspaceFiles.procedure_projection_entries`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/selectors.py)

```text
procedure_projection_entries: tuple[ProcedureProjectionCatalogEntry, ...]
```

<a id="api-workspacefiles-select"></a>

### `WorkspaceFiles.select`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/selectors.py)

```text
select(requested: str | Path) -> FileSelector
```

<a id="api-workspacefiles-path-for-file"></a>

### `WorkspaceFiles.path_for_file`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/selectors.py)

```text
path_for_file(file: str) -> Path
```

<a id="api-workspacefiles-path-for-procedure"></a>

### `WorkspaceFiles.path_for_procedure`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/selectors.py)

```text
path_for_procedure(procedure_identity: str) -> Path
```

## Procedure composition and execution

A Procedure is authored in one typed form, the `ProcedureSpec`
(`cruxible_client.contracts.procedures.authored`): JSON over MCP and HTTP, YAML
on the CLI, and the same model in Python. Every reference is a typed `Ref`
(`{"$ref": "input" | "param" | "step" | "item", "step"?, "path"?}`), never a
`$...` string; a guard and a repeat's `until` are the same typed closed
`Predicate` the closed transforms use (`eq`/`ne`/`lt`/`le`/`gt`/`ge`,
`in`/`not_in`, `present`/`absent`, `all_of`/`any_of`/`not`, and `count` of a
list); a guard's arms are typed actions: `{"abort": {code, message}}`,
`{"halt": reason, "message"?, "id"?}` or `{"goto": step}`. Every stored graph
node has a typed step, so `get` renders an accepted Procedure in exactly this
form.

Every Procedure has one shape (the Procedure template): read, call (fetch,
then derive), extract and claims, with filter/dedupe narrowing and inbox
egress. Computation lives in a provider derive (a call to a pure operation),
never in Procedure syntax, so authoring refuses every other step kind with
`cruxible.authoring.procedure_step_closed` at that step (`$.steps[i]`); the
return value is `returns: {from|fields}`, not a `project` step.

| Step | Graph kind | Notes |
|---|---|---|
| `read` (`query`) / `read` (`claim_type`) | `read` | Runs to the end under the read ceiling |
| `call` | `call` | Through a declared slot; `captures` makes it acquire |
| `extract` | `extract` | One Capture's record set, typed by its CaptureKind's layout |
| `transform` | `transform` | filter and dedupe only; shape, join, aggregate, union and derive are closed |
| `inbox` | `post_inbox` | Line only; observe authority |
| `claims` | `claims` | Typed records to Claims; its Mandate chooses propose or settle. |
| `project`, `guard`, `repeat`, `invoke`, `select`, `emit`, `halt` | (closed) | Refused at authoring; move the computation into a derive |

`Sequence` (`cruxible_client.authoring.procedures`) builds that spec directly:
each value step returns a `Handle`, and `handle["field"]` is the typed `Ref` to
one of its fields, checked against the fields the step is known to produce
(its declared output, a query read's view, or a supplied slot Contract).
`eq`, `gt`, `present`, `all_of`, `count`, ... build typed predicates for
filter and claims `where`/`when`. It has builders for the open step kinds only
(no `project`, `guard`, `halt`, `invoke`, `select`, `repeat` or `emit`, and
`transform` takes `filter` or `dedupe`); a spec carrying a closed step refuses
`procedure_step_closed` in `preview()` and at authoring. `spec()` is the spec;
`preview()` lowers it locally through the same shared lowering (structural
only: it does not verify runtime values, availability or authority); `build()`
returns `ProcedureInput(kind="procedure", spec=...)` or raises
`ProcedureCompositionError` carrying the preview.

The `@procedure` Python-source form is retired: a `source_request` (or a raw
graph `definition`) refuses `procedure_authoring_form_retired`, naming the spec.

| Run surface | Availability |
|---|---|
| Direct run (`Procedure.run`) | read, call, extract and the filter/dedupe transforms |
| Accepted Line (`cx.line(name).run()`) | Adds authorized post_inbox and claims paths |

`cx.get(f"Procedure:{name}")` reports which of these applies as `runnable`
(`direct`, `line` or `unsupported`) with the nodes behind it.

Graph legality does not promise availability in every run lane.

`Procedure.run` admits a new invocation. Read its retained status by run ID via
`ProcedureRun.refresh`; do not use fresh invocation as a generic historical
replay method. An admission refusal can have run_id=None. `result` is meaningful
under the returned status; detailed terminal fields are in the typed raw client
response. Measurement verdicts are distinct from execution success. A due
measurement can record a standing resolution/reading; pending/expired status
does not invent one. `readings` is read-only and carries its snapshot in cursors.

<a id="api-sequence"></a>

## `Sequence`

Import: `cruxible_client.authoring.procedures.Sequence`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/procedures.py)

```text
Sequence(
    procedure: str,
    *,
    input: Mapping[str, FieldType | str] | None = None,
    params: Mapping[str, FieldType | str] | None = None,
    output: Mapping[str, FieldType | str] | None = None,
    slots: Mapping[str, ProcedureSlot | Mapping[str, object]] | None = None,
    capabilities: Mapping[str, Capability] | None = None,
    contracts: Mapping[str, Contract] | None = None,
    description: str | None = None,
    activation: Literal['drain', 'abort', 'snapshot', 'epoch-check'] = 'snapshot',
    hard_caps: ProcedureLimits | None = None,
)
```

`capabilities` and `contracts` optionally supply accepted capabilities and
Contracts by `name@N`, so call handles check their field names locally; without
them a call's fields are checked at prepare.
`input` and `params` are `Handle`s on the Procedure's input and parameters.
Each value step returns a `Handle`; `handle["field"]` is its typed `Ref`.

| Method | Step | Returns |
|---|---|---|
| `read(name, *, query, params=None, id=None, next=None)` | a saved Query's rows | `Handle` |
| `read_claims(name, *, claim_type, subject, subject_kind=None, all=None, id=None, next=None)` | one ClaimType's Claims about a Subject | `Handle` |
| `call(name, *, slot, input, captures=None, effect_policy=None, id=None, next=None)` | a provider call through a declared slot (fetch, or a pure derive) | `Handle` |
| `extract(name, *, capture, records, header=(), key=None, duplicates='refuse_key', only_keys=None, id=None, next=None)` | record set `records` of one Capture, through its CaptureKind's layout: the layout supplies paths, keys, the row Contract and field rules (there is no `row`, `fields` or `complete_when` argument); `header` selects some of its header fields, and `key` may give a plain-string key part a Subject key type | `Handle` |
| `transform(name, *, kind, spec, id=None, next=None)` | `filter` or `dedupe` narrowing | `Handle` |
| `inbox(contract, *, fields, for_each=None, dedupe_key=(), max_items=None, id=None)` | typed items to the Line inbox | `None` |
| `claims(templates, *, for_each, subject, where=None, expect=None, id=None)` | typed records to Claims | `None` |
| `returns(value)` | the Procedure's return: a step, its `Handle`, `ReturnFrom` or `ReturnFields` | `None` |
| `spec()` | the `ProcedureSpec` this builder states | `ProcedureSpec` |
| `preview()` | the shared lowering, locally | `ProcedurePreview` |
| `build()` | `ProcedureInput(kind="procedure", spec=...)`, or `ProcedureCompositionError` | `ProcedureInput` |

<a id="api-procedurepreview"></a>

## `ProcedurePreview`

Import: `cruxible_client.authoring.procedures.ProcedurePreview`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/procedures.py)

| Field | Type | Default / construction |
|---|---|---|
| `name` | `str` | `Required` |
| `ready_for_prepare` | `bool` | `Required` |
| `spec` | `ProcedureSpec` | `Required`; the one authored form the builder states |
| `authority` | `AuthorityVerb \| None` | `None` |
| `nodes` | `tuple[dict[str, Any], ...]` | `()`; the lowered graph nodes |
| `edges` | `dict[str, dict[str, str]]` | factory |
| `terminals` | `tuple[str, ...]` | `()` |
| `returns` | `str \| None` | `None` |
| `errors` | `tuple[CompositionDiagnostic, ...]` | `()` |
| `pending_checks` | `tuple[str, ...]` | the checks preview leaves to prepare and admission |

<a id="api-compositiondiagnostic"></a>

## `CompositionDiagnostic`

Import: `cruxible_client.authoring.procedures.CompositionDiagnostic`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/procedures.py)

| Field | Type | Default / construction |
|---|---|---|
| `step` | `str \| None` | `None` |
| `code` | `str` | `Required` |
| `message` | `str` | `Required` |

<a id="api-procedure"></a>

## `Procedure`

Import: `cruxible_client.authoring.sdk.Procedure`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

<a id="api-procedure-ref"></a>

### `Procedure.ref`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
ref: ProcedureRef
```

<a id="api-procedure-definition"></a>

### `Procedure.definition`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
definition: ProcedureArtifact
```

The accepted Procedure artifact; `cx.get(procedure.ref)` reads its card, with
`runnable` and any unsupported nodes.

<a id="api-procedure-run"></a>

### Typed invocation and child inspection

`Procedure.input(**fields)` constructs an immutable record from the exact accepted
input contract. Pass it as `Procedure.run(input=record)`; successful
`ProcedureRun.result` follows the declared output contract. `ProcedureRun.succeeded`
guards result access, and `.children` returns authorized child run handles.
`cx.get("query:NAME")` shows a named query's parameters, and
`cx.query(name=NAME, params=..., receipt="full")` returns its result with the
replay receipt.

### `Procedure.run`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
run(
    *,
    input: Record | None = None,
    parameters: Record | None = None,
    bindings: Mapping[str, str] | None = None,
    at: AcceptedCoordinate | None = None,
    resolution_contract: ResolutionContractReference | None = None,
    trigger_event: TriggerEventReference | None = None,
) -> ProcedureRun
```

`parameters` (made by `procedure.params(...)`) are the run's values over the
Procedure's parameter defaults; `bindings` maps a slot to the provider that
serves it for this run (`{"slot": "provider"}`), fitted at admission.

<a id="api-procedure-measure"></a>

### `Procedure.measure`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
measure(
    *,
    run: ProcedureRun | str | None = None,
    measurements: Sequence[str] = (),
    at: AcceptedCoordinate | None = None,
) -> MeasurementBatch
```

Evaluate this Procedure's due measurements, crediting `run` if given.

Pending measurements are reported, not evaluated; a standing resolution
is returned rather than re-derived; calling again with the same run
replays the same reading.

### `Procedure.dispose_resolution`

```python
cx.accepted_procedure("release-guard").dispose_resolution(
    resolution_id, verdict="overturned", reason="Evidence omitted a failed region."
)
```

Records an `upheld` or `overturned` reviewer judgment under `GOVERNED_WRITE`,
attributed to the authenticated principal. Returns typed
`ProcedureResolutionDispositionResult` with the original disposition on an exact
retry, the standing answer ID (null after overturn), and `written_now`.
Get/history and readings expose the disposition. Overturn allows a later measure
to replace the answer inside its original window; it does not extend that window.
Retired/replaced contracts, unknown IDs, older answers, unavailable books, or a
same-verdict retry with a different reason/reviewer refuse.

Transport: `CruxibleClient.dispose_procedure_resolution(instance_id, name,
request=ProcedureResolutionDispositionRequest(...))`, over
`POST /api/v1/{instance_id}/procedures/{name}/resolution-dispositions`.

<a id="api-procedure-readings"></a>

### `Procedure.readings`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
readings(
    *,
    run: ProcedureRun | str | None = None,
    measurements: Sequence[str] = (),
    limit: int = 50,
    cursor: str | None = None,
    at: AcceptedCoordinate | None = None,
) -> api.ProcedureReadingsResult
```

Inspect measurement standing and retained readings. Never writes.

If retained payloads are unavailable, `unavailable_reading_count` reports the
known number of unavailable reading records. `unavailable_payloads` contains
at most `limit` representative digests, and affected contracts have status
`unavailable`; the sample is not a complete history of missing payloads.

A page's `cursor` continues that page's selection: the observation
instant and coordinate the first page was answered at travel inside
it, so passing the cursor back with the same `run`/`measurements`
pages the same selection even though this call stamps a fresh clock.

<a id="api-procedurerun"></a>

## `ProcedureRun`

Import: `cruxible_client.authoring.sdk.ProcedureRun`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

<a id="api-procedurerun-run-id"></a>

### `ProcedureRun.run_id`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
run_id: str | None
```

<a id="api-procedurerun-status"></a>

### `ProcedureRun.status`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
status: str
```

<a id="api-procedurerun-result"></a>

### `ProcedureRun.result`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
result: Record
```

<a id="api-procedurerun-receipt"></a>

### `ProcedureRun.receipt`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
receipt: str | None
```

<a id="api-procedurerun-coordinate"></a>

### `ProcedureRun.coordinate`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
coordinate: AcceptedCoordinate
```

<a id="api-procedurerun-track-record"></a>

### `ProcedureRun.track_record`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
track_record: tuple[GetProcedureTrackRecord, ...]
```

<a id="api-procedurerun-refresh"></a>

### `ProcedureRun.refresh`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
refresh() -> ProcedureRun
```

<a id="api-procedurerun-measure"></a>

### `ProcedureRun.measure`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
measure(*, measurements: Sequence[str]=()) -> MeasurementBatch
```

Credit this run's exact grain with every due measurement's standing answer.

## Projections and workspace

Access ProjectionBlocks through `cx.block`. Repin reads accepted backing
state and updates local declarations/manifests; it replaces prose only when
explicit body bytes are supplied. For claims/queries/artifacts, None preserves
the backing class and an empty sequence removes it. Query-only and artifact
backings are valid. `currency_policy` distinguishes `warn` from `require_current`.
Compact markers are the default; their local manifests are part of the view.

Sync checks declared block backings and reports drift; it writes nothing. It
does not regenerate the author’s prose or silently repin. It never raises on
drift: read `has_refusals` (a blocking finding under the configured currency
policy). `detach` is the explicit local page edit, and `dry_run=True` reports
what it would change without making it; `depublish` releases a block's
registration at the daemon. `repin(..., render=True)` writes the body from the
block's one query backing, and `repin(..., dry_run=True)` returns the stamp it
would write and writes nothing. The marker grammar is in the CLI
reference under "Projection block markers"; MCP agents use the
`cruxible_block_repin`, `cruxible_block_sync` (read-only) and
`cruxible_block_detach` (the page edit, previewed) tools, which
run this same adapter.

<a id="api-projectionblocks"></a>

## `ProjectionBlocks`

Import: `cruxible_client.authoring.sdk.ProjectionBlocks`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

<a id="api-projectionblocks-repin"></a>

### `ProjectionBlocks.repin`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
repin(
    file: str | SourceRef,
    block_id: str,
    *,
    claims: Sequence[str | ClaimRef] | None = None,
    queries: Sequence[str | QueryRef | tuple[str | QueryRef, Mapping[str, CanonicalValue]]] | None = None,
    artifacts: Sequence[ArtifactIdentity] | None = None,
    currency_policy: ProjectionCurrencyPolicy | None = None,
    backing_digest: str | None = None,
    evaluation_time: datetime | None = None,
    body: str | bytes | None = None,
    compact: bool = True,
    render: bool = False,
    dry_run: bool = False,
) -> ProjectionBlockStamp
```

Refresh backing pins and optionally replace this block's authored body.

Compact markers are the default: digest references with local manifests. Subsequent
repins preserve that format. `render` writes the body as a table or list from the
block's one query backing instead of `body`. `evaluation_time` defaults to now,
on this handle's clock; `dry_run` returns the stamp it would write and writes
nothing.

<a id="api-projectionblocks-sync"></a>

### `ProjectionBlocks.sync`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
sync(*paths: str | Path, all: bool = False) -> api.BlockSyncResult
```

Check each block against its backings; a pure check that writes nothing.

<a id="api-projectionblocks-detach"></a>

### `ProjectionBlocks.detach`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
detach(*paths: str | Path, dry_run: bool = False) -> api.BlockSyncResult
```

Strip retired blocks' markers from these pages, keeping each body as prose; live blocks are refused.

<a id="api-projectionblocks-depublish"></a>

### `ProjectionBlocks.depublish`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py)

```text
depublish(file_id: str | SourceRef, block_id: str, *, dry_run: bool | None = None, at: str | None = None) -> api.BlockDepublishResult
```

Release the registration that demands one page block; edits no page and retires no backing.
`file_id` is the stored projection file identity; the file and catalog entry need not still exist.

## Signing capabilities

ApprovalSigner and ClaimAttestationSigner are separate protocols.
Approval signs a reviewed candidate; Claim attestation signs a statement about
an exact Claim version. Local signers check key identity/custody and reread the
key for signing without sending private bytes to the daemon. An agent supplies
an operator-provisioned signer; connecting does not mint signing authority.
`LocalEd25519ClaimAttestationSigner.open` also needs signing_key_id and enforces
local directory/file permissions. An invalid or changed key refuses.

`prepare_claim_attestation` signs after resolving the exact prepared statement;
`append_prepared_claim_attestation` also submits it. The explicit environment
helper uses CRUXIBLE_PRINCIPAL_KEY (the key the settings file names) and resolves the authenticated actor;
this is not a search through arbitrary private-key locations.

<a id="api-approvalsigner"></a>

## `ApprovalSigner`

Import: `cruxible_client.authoring.signing.ApprovalSigner`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/signing.py)

<a id="api-approvalsigner-signer-id"></a>

### `ApprovalSigner.signer_id`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/signing.py)

```text
signer_id: str
```

<a id="api-approvalsigner-public-key"></a>

### `ApprovalSigner.public_key`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/signing.py)

```text
public_key: str
```

<a id="api-approvalsigner-sign"></a>

### `ApprovalSigner.sign`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/signing.py)

```text
sign(statement: ApprovalStatement) -> ApprovalAttestation
```

<a id="api-localed25519approvalsigner"></a>

## `LocalEd25519ApprovalSigner`

Import: `cruxible_client.authoring.signing.LocalEd25519ApprovalSigner`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/signing.py)

| Field | Type | Default / construction |
|---|---|---|
| `signer_id` | `str` | `Required` |
| `private_key_path` | `Path` | `Required` |
| `public_key` | `str` | `Required` |

<a id="api-localed25519approvalsigner-open"></a>

### `LocalEd25519ApprovalSigner.open`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/signing.py)

```text
open(
    *,
    signer_id: str,
    private_key_path: Path,
    expected_public_key: str,
    forbidden_roots: Sequence[Path],
) -> LocalEd25519ApprovalSigner
```

Validate custody and key identity without retaining private bytes.

<a id="api-localed25519approvalsigner-sign"></a>

### `LocalEd25519ApprovalSigner.sign`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/signing.py)

```text
sign(statement: ApprovalStatement) -> ApprovalAttestation
```

<a id="api-claimattestationv2signer"></a>

## `ClaimAttestationSigner`

Import: `cruxible_client.authoring.attestations.ClaimAttestationSigner`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/attestations.py)

<a id="api-claimattestationv2signer-signer"></a>

### `ClaimAttestationSigner.signer`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/attestations.py)

```text
signer: str
```

<a id="api-claimattestationv2signer-signing-key-id"></a>

### `ClaimAttestationSigner.signing_key_id`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/attestations.py)

```text
signing_key_id: str
```

<a id="api-claimattestationv2signer-sign-claim-attestation-v2"></a>

### `ClaimAttestationSigner.sign_claim_attestation_v2`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/attestations.py)

```text
sign_claim_attestation_v2(statement: ClaimAttestationStatement) -> ClaimAttestation
```

<a id="api-localed25519claimattestationsigner"></a>

## `LocalEd25519ClaimAttestationSigner`

Import: `cruxible_client.authoring.attestations.LocalEd25519ClaimAttestationSigner`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/attestations.py)

| Field | Type | Default / construction |
|---|---|---|
| `signer` | `str` | `Required` |
| `signing_key_id` | `str` | `Required` |
| `private_key_path` | `Path` | `Required` |
| `public_key` | `str` | `Required` |

<a id="api-localed25519claimattestationsigner-open"></a>

### `LocalEd25519ClaimAttestationSigner.open`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/attestations.py)

```text
open(
    *,
    signer: str,
    signing_key_id: str,
    private_key_path: Path,
    expected_public_key: str,
    forbidden_roots: Sequence[Path],
) -> 'LocalEd25519ClaimAttestationSigner'
```

<a id="api-localed25519claimattestationsigner-sign-claim-attestation-v2"></a>

### `LocalEd25519ClaimAttestationSigner.sign_claim_attestation_v2`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/attestations.py)

```text
sign_claim_attestation_v2(statement: ClaimAttestationStatement) -> ClaimAttestation
```

## Exported contract constructors

These models are directly exported from `cruxible_client`. Construct them with
keyword fields or validate mappings through `model_validate(...)`; serialize
with `model_dump(...)` / `model_dump_json(...)`, and inspect the full validation
schema with `model_json_schema()`. Validation occurs at construction, independently
of later authoring/admission checks. Constructing a model never accepts an artifact.

Fields/defaults below come from the current model definitions. Nested discriminator
unions remain defined by their linked schemas.
A `Field(...)` without a default is required even when it also declares bounds.


<a id="api-artifactidentity"></a>

### `ArtifactIdentity`

Import: `cruxible_client.ArtifactIdentity`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/artifacts.py)

Kind and name must already be NFC-normalized and canonical. `qualified` returns `kind:name`; it performs no lookup.

| Field | Type | Default / validation |
|---|---|---|
| `kind` | `str` | `Required` |
| `name` | `str` | `Required` |

<a id="api-artifactlifecycle"></a>

### `ArtifactLifecycle`

Import: `cruxible_client.ArtifactLifecycle`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/artifacts.py)

An optional predecessor is a tagged artifact digest. Lifecycle metadata does not itself retire an artifact; it is admitted with the governed definition.

| Field | Type | Default / validation |
|---|---|---|
| `state` | `Literal['live', 'retired']` | `'live'` |
| `predecessor_digest` | `str \| None` | `None` |

<a id="api-artifactpin"></a>

### `ArtifactPin`

Import: `cruxible_client.ArtifactPin`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/artifacts.py)

`role` must be canonical. `artifact_digest` is a tagged artifact digest; the identity alone does not pin a version.

| Field | Type | Default / validation |
|---|---|---|
| `role` | `str` | `Required` |
| `target` | `ArtifactIdentity` | `Required` |
| `artifact_digest` | `str` | `Required` |

<a id="api-claimadmissionpolicyv1"></a>

### `ClaimAdmissionPolicy`

Import: `cruxible_client.ClaimAdmissionPolicy`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policies.py)

Requirement groups must be sorted and unique by requirement ID, with IDs unique across kinds. Unknown freeze transition exceptions are refused.

| Field | Type | Default / validation |
|---|---|---|
| `tag` | `Literal['playbill-claim-admission-policy-v1']` | `'playbill-claim-admission-policy-v1'` |
| `corroboration_requirements` | `tuple[CorroborationRequirement, ...]` | `()` |
| `freeze_requirements` | `tuple[FreezeRequirement, ...]` | `()` |

<a id="api-claimresolutionpolicyv1"></a>

### `ClaimResolutionPolicy`

Import: `cruxible_client.ClaimResolutionPolicy`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policies.py)

Eligible verdicts are nonempty, sorted, and unique; basis kinds are sorted and unique. Many-cardinality requires `selector="all"`; one-cardinality cannot select all contenders.

| Field | Type | Default / validation |
|---|---|---|
| `tag` | `Literal['playbill-claim-resolution-policy-v1']` | `'playbill-claim-resolution-policy-v1'` |
| `cardinality` | `ClaimCardinality` | `Required` |
| `eligible_verdicts` | `tuple[ClaimVerdict, ...]` | `Required` |
| `required_basis_kinds` | `tuple[str, ...]` | `()` |
| `require_current` | `bool` | `True` |
| `selector` | `Literal['all', 'only_contender']` | `Required` |
| `conflict_result` | `Literal['unresolved', 'refuse']` | `'unresolved'` |

<a id="api-canonicaldurationv1"></a>

### `CanonicalDuration`

Import: `cruxible_client.CanonicalDuration`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py)

Duration is represented in integer microseconds, not floating-point seconds. Procedure budgets/caps additionally require their wall-clock duration to be nonzero.

| Field | Type | Default / validation |
|---|---|---|
| `tag` | `Literal['playbill-duration-v1']` | `'playbill-duration-v1'` |
| `microseconds` | `int` | `Field(ge=0)` |

<a id="api-contractschema"></a>

### `ProcedureBudget`

Import: `cruxible_client.ProcedureBudget`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/models.py)

Wall-clock budget must be nonzero. Omitted optional result/item limits do not disable effective daemon policy. Bounds in the field declarations remain enforced.

| Field | Type | Default / validation |
|---|---|---|
| `tag` | `Literal['playbill-procedure-budget-v1']` | `'playbill-procedure-budget-v1'` |
| `wall_clock` | `CanonicalDuration` | `Required` |
| `max_provider_calls` | `int` | `Field(ge=0, le=1000000)` |
| `max_capture_bytes` | `int` | `Field(ge=0, le=2 ** 63 - 1)` |
| `max_result_bytes` | `int \| None` | `Field(default=None, ge=1, exclude_if=lambda v: v is None)` |
| `max_items` | `int \| None` | `Field(default=None, ge=1, le=2 ** 31 - 1, exclude_if=lambda value: value is None)` |
| `max_read_rows` | `int \| None` | `None` |

<a id="api-proceduredefinition"></a>

### `ProcedureDefinition`

Import: `cruxible_client.ProcedureDefinition`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/models.py)

The one Procedure graph format (8), the stored form a `ProcedureSpec` lowers to. Every dependency field names a governed identity; an execution plan resolves each to its exact pin at the run's accepted coordinate. `slots` names, per slot, the capability its provider calls go through (pinned by digest at acceptance) and optionally `may_truncate`; the Procedure never names a provider, and a Line binds every slot to one exact build and operation when it is accepted.

| Field | Type | Default / validation |
|---|---|---|
| `graph_format` | `Literal[8]` | `8` |
| `name` | `str` | `Required` |
| `description` | `str \| None` | `None` |
| `contract_in` | `ArtifactNameRef` | `Required` |
| `contract_out` | `ArtifactNameRef` | `Required` |
| `parameter_contract` | `ArtifactNameRef \| None` | `None` |
| `parameter_defaults` | `dict[str, object]` | `{}`; omitted when empty; each param's default, checked against its field at acceptance |
| `nodes` | `tuple[ProcedureNode, ...]` | `Required` |
| `returns` | `str \| None` | `None` |
| `slots` | `dict[str, ProcedureSlot]` | `Field(default_factory=dict)`; omitted when empty |
| `measurements` | `tuple[ProcedureMeasurementDeclaration, ...]` | `()` |
| `hard_caps` | `ProcedureHardCaps` | `Required` |
| `terminal_capability` | `Literal[1, 2, 3]` | `Required`; authoring derives it from the terminals and invoked children |
| `annotations` | `object` | `Field(default_factory=dict)` |

<a id="api-procedurehardcapsv3"></a>

### `ProcedureHardCaps`

Import: `cruxible_client.ProcedureHardCaps`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/models.py)

Maximum wall-clock duration must be nonzero. Caps constrain declared/effective execution; their values do not grant execution authority.

| Field | Type | Default / validation |
|---|---|---|
| `tag` | `Literal['playbill-procedure-hard-caps-v1']` | `'playbill-procedure-hard-caps-v1'` |
| `max_wall_clock` | `CanonicalDuration` | `Required` |
| `max_provider_calls` | `int` | `Field(ge=0, le=1000000)` |
| `max_capture_bytes` | `int` | `Field(ge=0, le=2 ** 63 - 1)` |
| `max_result_bytes` | `int \| None` | `Field(default=None, ge=1, exclude_if=lambda v: v is None)` |
| `max_items` | `int` | `Field(ge=1, le=2 ** 31 - 1)` |
| `max_repeat_attempts` | `int` | `Field(ge=1, le=2 ** 31 - 1)` |
| `max_read_rows` | `int` | `100000` |

<a id="api-procedureownedcontractv1"></a>

<a id="api-procedurepinslotrefv1"></a>

<a id="api-procedurepinslotv1"></a>

<a id="api-projectnodev3"></a>

### `ProjectNode`

Import: `cruxible_client.ProjectNode`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/models.py)

Pure projection under the declared output contract. It does not invoke a provider or mutate accepted state.

| Field | Type | Default / validation |
|---|---|---|
| `kind` | `Literal['project']` | `'project'` |
| `node_id` | `str` | `Required` |
| `fields` | `object` | `Required` |
| `literal` | `object` | `None` |
| `leaf` | `bool` | `False` |
| `as_` | `str` | `Field(alias='as')` |
| `next` | `str \| None` | `None` |

<a id="api-propertyschema"></a>

<a id="api-transformnodev3"></a>

### `TransformNode`

Import: `cruxible_client.TransformNode`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/models.py)

A contracted built-in transformation, restricted to the transform kind/specification in the versioned graph contract.

| Field | Type | Default / validation |
|---|---|---|
| `kind` | `Literal['transform']` | `'transform'` |
| `node_id` | `str` | `Required` |
| `transform_kind` | `TransformKind` | `Required` |
| `spec` | `ProcedureTransformSpec` | `Required` |
| `as_` | `str` | `Field(alias='as')` |
| `next` | `str \| None` | `None` |

## Shared authoring inputs

`cruxible_client.authoring.inputs` re-exports
`cruxible_client.contracts.authoring.inputs`. These strict typed inputs are
the shared declarative authoring surface; they are not a second orchestration
API. Unknown fields refuse. Accepted references resolve at the intent base;
carried contracts belong to their Procedure; slots are intentionally deferred.
An exact accepted pin is not silently converted to a different version.

The field tables below are the declared constructor fields/defaults. Pydantic
Field(...) entries show actual constraints/factories, not values to copy into
payloads. Model validators impose additional cross-field rules: notably exactly
the discriminated member kinds. Retired exact-content inputs refuse with a Documents repair.
Use model validation rather than constructing an unvalidated dictionary.

<a id="api-literalobjectinput"></a>

## `LiteralObjectInput`

Import: `cruxible_client.contracts.authoring.inputs.LiteralObjectInput`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

| Field | Type | Default / construction |
|---|---|---|
| `kind` | `Literal['literal']` | `Required` |
| `value` | `object` | `Required` |

<a id="api-subjectobjectinput"></a>

## `SubjectObjectInput`

Import: `cruxible_client.contracts.authoring.inputs.SubjectObjectInput`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

| Field | Type | Default / construction |
|---|---|---|
| `kind` | `Literal['subject']` | `Required` |
| `subject` | `str` | `Required` |

<a id="api-exactcontentobjectinput"></a>

## `ExactContentObjectInput`

Import: `cruxible_client.contracts.authoring.inputs.ExactContentObjectInput`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

| Field | Type | Default / construction |
|---|---|---|
| `kind` | `Literal['exact_content']` | `Required` |
| `text` | `str \| None` | `None` |
| `content_base64` | `str \| None` | `None` |

<a id="api-selfsourceinput"></a>

## `SelfSourceInput`

Import: `cruxible_client.contracts.authoring.inputs.SelfSourceInput`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

| Field | Type | Default / construction |
|---|---|---|
| `kind` | `Literal['self_source']` | `Required` |
| `body` | `str` | `Required` |

<a id="api-workingselectioninput"></a>

## `WorkingSelectionInput`

Import: `cruxible_client.contracts.authoring.inputs.WorkingSelectionInput`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

| Field | Type | Default / construction |
|---|---|---|
| `kind` | `Literal['working_selection']` | `Required` |
| `source_id` | `str` | `Required` |

<a id="api-existingcaptureinput"></a>

## `ExistingCaptureInput`

Import: `cruxible_client.contracts.authoring.inputs.ExistingCaptureInput`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

| Field | Type | Default / construction |
|---|---|---|
| `kind` | `Literal['existing_capture']` | `Required` |
| `capture_digest` | `str` | `Required` |

<a id="api-acceptedreferenceinput"></a>

<a id="api-slotreferenceinput"></a>

<a id="api-carriedcontractreferenceinput"></a>

<a id="api-carriedcontractinput"></a>

<a id="api-claimdispositioninput"></a>

## `ClaimDispositionInput`

Import: `cruxible_client.contracts.authoring.inputs.ClaimDispositionInput`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

| Field | Type | Default / construction |
|---|---|---|
| `claim_id` | `str` | `Required` |
| `disposition` | `Literal['not_tested', 'support', 'contradict', 'unsure']` | `Required` |

<a id="api-claiminput"></a>

## `ClaimInput`

Import: `cruxible_client.contracts.authoring.inputs.ClaimInput`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

| Field | Type | Default / construction |
|---|---|---|
| `kind` | `Literal['claim']` | `Required` |
| `subject` | `str` | `Required` |
| `predicate` | `str` | `Required` |
| `qualifier` | `str \| None` | `None` |
| `object` | `AuthoringObjectInput` | `Required` |
| `role` | `Literal['normative', 'observation', 'environment_binding', 'derivation']` | `Required` |
| `effective_from` | `datetime \| None` | `None` |
| `effective_until` | `datetime \| None` | `None` |
| `rationale` | `str` | `Required` |
| `source` | `AuthoringSourceInput` | `Required` |
| `citation_role` | `Literal['evidence', 'copy'] \| None` | `None` |
| `revises` | `str \| None` | `None`; Claim ID this Claim revises; omit to state a new Claim. |
| `dispositions` | `tuple[ClaimDispositionInput, ...]` | `()` |

<a id="api-procedureinput"></a>

## `ProcedureInput`

Import: `cruxible_client.contracts.authoring.inputs.ProcedureInput`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

| Field | Type | Default / construction |
|---|---|---|
| `kind` | `Literal['procedure']` | `Required` |
| `spec` | `ProcedureSpec` | `Required` |
| `retire` | `bool` | `False` |

<a id="api-subjectinput"></a>

## `SubjectInput`

Import: `cruxible_client.contracts.authoring.inputs.SubjectInput`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

| Field | Type | Default / construction |
|---|---|---|
| `kind` | `Literal['subject']` | `Required` |
| `subject_kind` | `str` | `Required`; The kind to create, e.g. 'dev.decision'. |
| `key` | `dict[str, str \| int \| bool \| SubjectObjectInput] \| str \| int \| bool` | `{}`; Key ClaimType (predicate or short name) -> value, or just the value when the kind has one key; omit for a minted kind. A pair's end is {"kind": "subject", "subject": ...}. |
| `rationale` | `str \| None` | `None`; Why this Subject exists; the key Claims' self evidence. |
| `create_new` | `bool` | `False`; Hint kinds only: create another Subject even though one holds this key (assert semantic.distinct_from between them); otherwise the key resolves to it. |

<a id="api-querydefinitioninput"></a>

## `QueryDefinitionInput`

Import: `cruxible_client.contracts.authoring.inputs.QueryDefinitionInput`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

| Field | Type | Default / construction |
|---|---|---|
| `kind` | `Literal['query_definition']` | `Required` |
| `query_definition` | `QuerySpecInput \| QueryDefinitionSpec \| QueryDefinition` | `Required` |

<a id="api-approvalpolicyinput"></a>

## `ApprovalPolicyInput`

Import: `cruxible_client.contracts.authoring.inputs.ApprovalPolicyInput`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

| Field | Type | Default / construction |
|---|---|---|
| `kind` | `Literal['approval_policy']` | `Required` |
| `approval_policy` | `ApprovalPolicy` | `Required` |

<a id="api-procedureruntimepolicyinput"></a>

## `ProcedureRuntimePolicyInput`

Import: `cruxible_client.contracts.authoring.inputs.ProcedureRuntimePolicyInput`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

| Field | Type | Default / construction |
|---|---|---|
| `kind` | `Literal['procedure_runtime_policy']` | `Required` |
| `procedure_runtime_policy` | `ProcedureRuntimePolicy` | `Required` |

<a id="api-claimtypeinput"></a>

## `ClaimTypeInput`

Import: `cruxible_client.contracts.authoring.inputs.ClaimTypeInput`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

| Field | Type | Default / construction |
|---|---|---|
| `kind` | `Literal['claim_type']` | `Required` |
| `claim_type` | `ClaimType` | `Required` |

<a id="api-claimtypesuccessioninput"></a>

## `ClaimTypeSuccessionInput`

Import: `cruxible_client.contracts.authoring.inputs.ClaimTypeSuccessionInput`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

| Field | Type | Default / construction |
|---|---|---|
| `kind` | `Literal['claim_type_succession']` | `Required` |
| `successor` | `ClaimType` | `Required` |
| `dependents` | `tuple[ClaimTypeSuccessionDependent, ...]` | `()` |
| `carry_all` | `bool` | `False`; carry every dependent to the successor |
| `retire_dependents` | `Optional[Literal['was-rescinded', 'was-wrong', 'superseded']]` | `None`; Retire every live Claim of the closure dependents does not name, with this reason, and carry the rest; what retiring a ClaimType (a retired successor) owes its dependents. |

<a id="api-claimretirementinput"></a>

## `ClaimRetirementInput`

Import: `cruxible_client.contracts.authoring.inputs.ClaimRetirementInput`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

| Field | Type | Default / construction |
|---|---|---|
| `kind` | `Literal['claim_retirement']` | `Required` |
| `retires` | `str` | `Required`; the Claim ID |
| `reason` | `ClaimRetirementReason` | `Required` |
| `effective_until` | `datetime \| None` | `None` |
| `dependents` | `tuple[ClaimRetireDependent, ...]` | `()` |

<a id="api-proceduremandateinputv1"></a>

## `ProcedureMandateInput`

Import: `cruxible_client.contracts.authoring.inputs.ProcedureMandateInput`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

| Field | Type | Default / construction |
|---|---|---|
| `tag` | `Literal['playbill-procedure-mandate-input-v1']` | `'playbill-procedure-mandate-input-v1'` |
| `kind` | `Literal['procedure_mandate']` | `Required` |
| `name` | `str` | `Required` |
| `line_name` | `str` | `Required` |
| `grants` | `Literal['propose', 'settle']` | `Required` |
| `namespace` | `tuple[str, ...]` | `()`; required except with `scope: observations`, which defaults it to `claims` |
| `valid_from` | `datetime` | `Required` |
| `expires_at` | `datetime` | `Required` |
| `scope` | `tuple[MandateScopeAuthoring, ...] \| Literal['observations']` | `()`; for a settle grant, the ClaimTypes it may settle and, per change kind, the evidence bases (`extracted`, `measured`, `derived`, `absence`) that settle; `value: {from, to}` for enum and bool types. `observations`: every observation-only ClaimType the Line's Procedure writes, lowered to that exact per-ClaimType scope |
| `include_derived` | `bool` | `False`; `scope: observations` only: also settle values on basis `derived` |
| `subject_scope` | `tuple[SemanticAddress, ...] \| None` | `None` |
| `subjects` | `Optional[Literal['expected']]` | `None` |
| `condition` | `MandateConditionAuthoring \| None` | `None`; a settle grant's condition query, with its fallback (`refuse` or `propose`) |
| `subject_creation` | `tuple[str, ...]` | `()`; Settle grants only: Subject kinds a run may create by key; their new Subjects and key Claims settle with the change. A propose grant names subjects/<kind> in its namespace instead. |
| `suspended` | `bool` | `False` |
| `retire` | `bool` | `False` |

<a id="api-acquisitionpolicyinput"></a>

<a id="api-lineinput"></a>

## `LineInput`

Import: `cruxible_client.contracts.authoring.inputs.LineInput`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

One Line: a stable instantiation of an accepted or same-set Procedure. It runs
when run explicitly, or, once enabled, when a Trigger aimed at it fires; author
its schedule with a `TriggerInput`. A Line that proposes or settles needs a live
ProcedureMandate covering its Procedure; an observe-only Line needs none.

| Field | Type | Default / construction |
|---|---|---|
| `kind` | `Literal['line']` | `Required` |
| `name` | `str` | `Required` |
| `procedure_name` | `str` | `Required` |
| `bindings` | `dict[Annotated[str, FieldInfo(annotation=None, required=True, metadata=[MinLen(min_length=1), MaxLen(max_length=512)])], Annotated[str, FieldInfo(annotation=None, required=True, metadata=[MinLen(min_length=1), MaxLen(max_length=650)])]]` | `{}`; Slot -> 'provider[/build]#operation' (or 'provider[/build]'); an invoked child's slot is '<invoke node>.<slot>'. Omitted slots are fitted. |
| `findings` | `LineFindings` | `Field(default_factory=LineFindings)` |
| `acquisition` | `dict[str, LineAcquisitionRule]` | `{}`; Per capture output <alias>.<field> (an invoked child's: <invoke node path>.<alias>.<field>): {max_age, on_unavailable, on_stale, on_oversized, permitted_replayability, origins}. A capture output left out runs under the core default: any age, refuse when unavailable, stale or oversized, any replay class, any origin. |
| `max_authority` | `Literal['observe', 'propose', 'settle'] \| None` | `None` (the Procedure's capability) |
| `trigger_input` | `str \| None` | `None` |
| `parameters` | `dict[str, object]` | `{}`; checked against the Procedure's input contract |
| `budgets` | `dict[str, int] \| None` | `None` (the Procedure's hard caps) |
| `occurrence_epoch` | `int` | `1` |
| `retire` | `bool` | `False` |

<a id="api-triggerinput"></a>

## `TriggerInput`

Import: `cruxible_client.contracts.authoring.inputs.TriggerInput`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

One Trigger: a schedule aimed at exactly one Line or internal action. A Line
target names an accepted or same-set Line and takes any schedule that supplies
its input, and does nothing until the Line is enabled; an internal action
(`floor.refresh`, `evidence.sweep`, `prediction.anchor_retry`) takes a cadence, cron or generation-accepted schedule and
needs no enablement. Cron expressions are
always evaluated in UTC; convert local times first (09:00 New York in winter
is 14:00 UTC). A Trigger is changed or retired (`retire`) through a successor.

For Capture landings, name the contract:

```json
{"kind":"trigger","name":"on-advisory","line_name":"triage",
 "schedule":{"kind":"capture_landing","capture_contract":"security.advisory"}}
```

`AuthoringTriggerSchedule` admits cadence, cron, generation-accepted,
`CaptureLandingByNameSchedule` and `WindowCloseAuthoringSchedule`. Capture landings
and Capture-anchored windows take contract names only; exact `event` selectors
are refused. A Capture window is authored as:

```json
{"kind":"window_close","window":{"kind":"capture_event",
 "capture_contract":"security.advisory","duration_seconds":60}}
```

The SDK equivalent is `WindowCloseAuthoringSchedule(window=CaptureEventByNameWindow(
capture_contract="security.advisory", duration_seconds=60))`, importing both
models from `cruxible_client.contracts.authoring.models`. Fixed windows use
`WindowCloseAuthoringSchedule(window=FixedWindow(...))`.
With `retire=True`, core retains the predecessor's stored schedule and target
without resolution and ignores the supplied schedule. Prepare/preview returns `resolved_trigger_contracts`: each
`ResolvedTriggerCaptureContract` has `trigger_name` and an exact `event`
(`CaptureEventSelector`, including contract identity and digest). Missing,
retired or wrong-kind contracts refuse with a repair; a Source-pinned Line must
accept the same digest. Next: submit the prepared intent, then enable the Line.

| Field | Type | Default / construction |
|---|---|---|
| `kind` | `Literal['trigger']` | `Required` |
| `name` | `str` | `Required` |
| `schedule` | `AuthoringTriggerSchedule` | `Required`; `CronSchedule.expression` is five UTC fields and names no timezone |
| `line_name` | `str \| None` | `None`; the Line this Trigger runs |
| `action` | `InternalActionName \| None` | `None`; a registered internal action |
| `runbook_name` | `str \| None` | `None`; The Runbook this Trigger runs (cadence, cron or generation_accepted); each Line step runs under that Line's own enablement. |
| `retire` | `bool` | `False` |

## Provider slots

A Procedure names no provider. Each provider-calling node names a slot, and
each slot names a capability (`{"capability": "name@N"}`, optionally
`"may_truncate": true`): an immutable, versioned artifact with a request
Contract, a result Contract and an effect. A provider operation declares the
capability names it `serves` and carries its own copies of its shapes. A Line
binds each slot to one exact build and operation when it is accepted:
`bindings` names `provider[/build][#operation]` per slot, and a slot left out
is fitted to the one live operation that serves its capability and fits it
(request, result, effect, and layout coverage of every Capture field). No such
operation refuses `cruxible.line.slot_unfilled` (naming those that declare the
capability but do not fit); several refuse `cruxible.line.slot_ambiguous`; a
named operation that does not fit refuses `cruxible.line.binding_unfit`, and
one that does not serve the capability `cruxible.line.binding_undeclared`.
Runs use the Line's binding as recorded and recheck it at admission, never
refitting. A direct `procedure run` fits its slots the same way when the
request is admitted (`--bind slot=provider`, or `bindings={"slot": "provider"}`
to the SDK's `Procedure.run`) and records that ephemeral spec's digest with
the run. `Sequence.extract(name, capture=..., records="set")` reads a record
set of the Capture's CaptureKind layout; the layout supplies paths, keys, the
row Contract and field rules.

## `ChangeSetInput`

Import: `cruxible_client.contracts.authoring.inputs.ChangeSetInput`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

| Field | Type | Default / construction |
|---|---|---|
| `kind` | `Literal['change_set']` | `Required` |
| `members` | `tuple[AuthoringChangeSetMemberInput, ...]` | `Field(min_length=1)` |
| `rationale` | `str \| None` | `Field(default=None, max_length=CHANGE_SET_RATIONALE_MAX_LENGTH)` |

<a id="api-authoringinputerror"></a>

## `AuthoringInputError`

Import: `cruxible_client.contracts.authoring.inputs.AuthoringInputError`. [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py)

| Field | Type | Default / construction |
|---|---|---|
| `code` | `str` | `Required` |
| `field_path` | `str` | `Required` |
| `message` | `str` | `Required` |
| `repair` | `str` | `Required` |

## Lower-level HTTP client

`CruxibleClient` is synchronous, exported from `cruxible_client`. Construct
with exactly one of base_url or socket_path, an optional explicit bearer
token, and an optional principal ID sent as `X-Cruxible-Principal-Id` (with
daemon auth off it is a claim of identity, not authentication); unlike Cruxible.connect, this constructor does not resolve workspace
context or perform the SDK compatibility/orientation workflow. Use a context
manager or close(). Public methods below retain explicit instance IDs and
typed request/response contracts. A method whose signature takes `request`
expects that model, not an invented SDK payload.

Each method’s complete signature is listed, with its HTTP operation when directly
declared in the client. GET reads are subject to visibility and snapshot rules;
POST can be a read, preflight, append, or governed mutation according to the
operation. HTTP verb alone does not indicate acceptance. Methods never turn a
returned proposal into an approval without a separate explicit operation.
Exceptions are decoded through ErrorResponse/response_to_error. Shape-invalid
responses can raise validation errors; ambiguous transport completion must be
checked before retrying a write.

```text
CruxibleClient(*, base_url: str | None=None, socket_path: str | None=None, token: str | None=None, principal_id: str | None=None, permission_ceiling: Literal['read_only', 'governed_write', 'graph_write'] | None=None) -> None
```

`permission_ceiling` caps every request this client makes at that tier: the
daemon serves the lower of it and the request's own authority, so a client can
only lower what it may do.

<a id="api-cruxibleclient-close"></a>

### `CruxibleClient.close`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
close() -> None
```

<a id="api-cruxibleclient-enter"></a>

### `CruxibleClient.__enter__`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
__enter__() -> CruxibleClient
```

<a id="api-cruxibleclient-exit"></a>

### `CruxibleClient.__exit__`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
__exit__(*_args: object) -> None
```

<a id="api-cruxibleclient-version"></a>

### `CruxibleClient.version`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
version() -> str
```

<a id="api-cruxibleclient-daemon-identity"></a>

### `CruxibleClient.daemon_identity`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
daemon_identity(*, timeout: float | None = None) -> tuple[str, str | None]
```

The daemon's version and the boot id of its process image, from `/version`. A
restarted daemon answers with a new boot id.

<a id="api-cruxibleclient-check-projection-blocks"></a>

### `CruxibleClient.check_projection_blocks`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
check_projection_blocks(
    instance_id: str,
    *,
    request: contracts.ProjectionCheckRequest,
) -> contracts.ProjectionCheckResult
```

HTTP: `POST f'/api/v1/{instance_id}/projections/check'`.

<a id="api-cruxibleclient-read-block-sync-backing"></a>

### `CruxibleClient.read_block_sync_backing`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
read_block_sync_backing(
    instance_id: str,
    *,
    request: contracts.BlockSyncReadRequest,
) -> contracts.BlockSyncReadResult
```

HTTP: `POST f'/api/v1/{instance_id}/projections/sync-backing'`.

<a id="api-cruxibleclient-server-info"></a>

### `CruxibleClient.server_info`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
server_info() -> contracts.ServerInfoResult
```

HTTP: `GET '/api/v1/server/info'`.

<a id="api-cruxibleclient-server-restart"></a>

### `CruxibleClient.server_restart`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
server_restart() -> contracts.ServerRestartResult
```

HTTP: `POST '/api/v1/server/restart'`.

<a id="api-cruxibleclient-server-stop"></a>

### `CruxibleClient.server_stop`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
server_stop() -> contracts.ServerStopResult
```

HTTP: `POST '/api/v1/server/stop'`.

<a id="api-cruxibleclient-create-host"></a>

### `CruxibleClient.create_host`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
create_host(
    *,
    instance_id: str | None = None,
    workspace_root: str | None = None,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.HostResult
```

HTTP: `POST '/api/v1/runtime/instances'`.

<a id="api-cruxibleclient-declare-block"></a>

### `CruxibleClient.declare_block`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
declare_block(
    instance_id: str,
    stamp: Mapping[str, Any],
) -> contracts.BlockDeclareResult
```

HTTP: `POST f'/api/v1/{instance_id}/blocks/declare'`.

<a id="api-cruxibleclient-observe-blocks"></a>

### `CruxibleClient.observe_blocks`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
observe_blocks(
    instance_id: str,
    *,
    pages: Sequence[DeclaredBlockPageObservation],
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.BlockObserveResult
```

HTTP: `POST f'/api/v1/{instance_id}/blocks/observe'`. Records the declared blocks
read on the pages a `block repin` or `block sync` touched, for block-churn
detection; the block adapter calls it.

<a id="api-cruxibleclient-depublish-block"></a>

### `CruxibleClient.depublish_block`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
depublish_block(
    instance_id: str,
    file_id: str,
    block_id: str,
    *,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.BlockDepublishResult
```

HTTP: `POST f'/api/v1/{instance_id}/blocks/depublish'`.

<a id="api-cruxibleclient-host-workspace-detach"></a>

### `CruxibleClient.host_workspace_detach`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
host_workspace_detach(
    instance_id: str,
    *,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.WorkspaceDetachResult
```

HTTP: `POST f'/api/v1/{instance_id}/workspace-detach'`.

<a id="api-cruxibleclient-host-workspace-registration"></a>

### `CruxibleClient.host_workspace_registration`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
host_workspace_registration(
    instance_id: str,
    *,
    workspace_root: str | None = None,
) -> contracts.HostWorkspaceRegistration
```

HTTP: `GET f'/api/v1/{instance_id}/workspace-registration'`.

<a id="api-cruxibleclient-show-host"></a>

### `CruxibleClient.show_host`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
show_host(instance_id: str) -> contracts.HostInspection
```

HTTP: `GET f'/api/v1/{instance_id}/host'`.

<a id="api-cruxibleclient-claim-runtime-bootstrap"></a>

### `CruxibleClient.claim_runtime_bootstrap`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
claim_runtime_bootstrap(
    instance_id: str,
    bootstrap_secret: str,
    *,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.RuntimeCredentialBootstrapResult
```

HTTP: `POST f'/api/v1/{instance_id}/runtime/bootstrap/claim'`.

<a id="api-cruxibleclient-create-runtime-credential"></a>

### `CruxibleClient.create_runtime_credential`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
create_runtime_credential(
    instance_id: str,
    *,
    principal_id: str,
    permission_mode: contracts.RuntimeCredentialPermissionMode,
    label: str | None = None,
    principal_proof: RuntimeCredentialPrincipalProof | None = None,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.RuntimeCredentialResult
```

HTTP: `POST f'/api/v1/{instance_id}/runtime/credentials'`.

Mints a credential that acts as `principal_id`. The daemon refuses unless the
principal is registered and active and the request carries its authority:
either the request already acts as that principal, or `principal_proof` is its
single-use consent signed with its registered key
(`cruxible_client.authoring.signing.sign_runtime_credential_mint`). An admin
credential alone is never enough. `label` is a description only.

<a id="api-cruxibleclient-list-runtime-credentials"></a>

### `CruxibleClient.list_runtime_credentials`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
list_runtime_credentials(instance_id: str) -> contracts.RuntimeCredentialListResult
```

HTTP: `GET f'/api/v1/{instance_id}/runtime/credentials'`.

<a id="api-cruxibleclient-revoke-runtime-credential"></a>

### `CruxibleClient.revoke_runtime_credential`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
revoke_runtime_credential(
    instance_id: str,
    credential_id: str,
    *,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.RuntimeCredentialResult
```

HTTP: `POST f'/api/v1/{instance_id}/runtime/credentials/{credential_id}/revoke'`.

<a id="api-cruxibleclient-rotate-runtime-credential"></a>

### `CruxibleClient.rotate_runtime_credential`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
rotate_runtime_credential(
    instance_id: str,
    credential_id: str,
    *,
    principal_proof: RuntimeCredentialPrincipalProof | None = None,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.RuntimeCredentialResult
```

HTTP: `POST f'/api/v1/{instance_id}/runtime/credentials/{credential_id}/rotate'`.

A credential bound to a principal is replaced only with that principal's
authority, exactly as minting one: the request acts as the principal, or
`principal_proof` is its signed consent to the credential's current mode and
label. An unbound operator credential rotates on the admin tier alone.

<a id="api-cruxibleclient-init"></a>

### `CruxibleClient.init`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
init(
    instance_id: str,
    *,
    principals: Sequence[Mapping[str, Any]],
    operating_profile: Literal['local', 'cloud'] = 'local',
    require_independent_approval: bool = False,
    workspace_root: str | None = None,
    git_object_format: Literal['sha1', 'sha256'] | None = None,
    mirror_url: str | None = None,
) -> contracts.InitResult
```

HTTP: `POST f'/api/v1/{instance_id}/init'`. Each of `principals` is a
`PrincipalRecord` mapping with a public key the caller already generated. The
`Cruxible` SDK has no init: creating an instance is a CLI step (`cruxible init
--principal-id owner`, with `--reviewer-key-dir DIR
--require-independent-approval` for a second approver), which starts the
daemon, generates the keys, installs the base kit and remembers the context
that `Cruxible.connect()` then resolves.

<a id="api-cruxibleclient-store-body"></a>

### `CruxibleClient.store_body`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
store_body(instance_id: str, content: bytes) -> contracts.CasObjectResult
```

HTTP: `POST f'/api/v1/{instance_id}/bodies'`.

<a id="api-cruxibleclient-decommission-instance"></a>

### `CruxibleClient.decommission_instance`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
decommission_instance(
    instance_id: str,
    *,
    reason: str,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.InstanceDecommissionResult
```

HTTP: `POST f'/api/v1/{instance_id}/instance/decommission'`.

<a id="api-cruxibleclient-rebuild-next"></a>

### `CruxibleClient.rebuild_next`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
rebuild_next(instance_id: str) -> contracts.NextRebuildResult
```

HTTP: `POST f'/api/v1/{instance_id}/instance/rebuild-next'`.

Drops the next worker's facts and rows and derives them again from nothing: the
operator's repair when a stalled `next` consumer names it. It changes no accepted
state and no evidence; `ADMIN` only.

<a id="api-cruxibleclient-set-ledger-mirror"></a>

### `CruxibleClient.set_ledger_mirror`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
set_ledger_mirror(
    instance_id: str,
    *,
    url: str,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.LedgerMirror
```

HTTP: `POST f'/api/v1/{instance_id}/ledger/mirror'`.

<a id="api-cruxibleclient-publish-ledger"></a>

### `CruxibleClient.publish_ledger`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
publish_ledger(
    instance_id: str,
    *,
    timeout: float = 60.0,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.LedgerMirror
```

HTTP: `POST f'/api/v1/{instance_id}/ledger/publish'`.

<a id="api-cruxibleclient-clear-ledger-mirror"></a>

### `CruxibleClient.clear_ledger_mirror`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
clear_ledger_mirror(
    instance_id: str,
    *,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.LedgerMirrorCleared
```

HTTP: `POST f'/api/v1/{instance_id}/ledger/mirror/clear'`.

<a id="api-cruxibleclient-list-provider-packages"></a>

### `CruxibleClient.list_provider_packages`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
list_provider_packages(instance_id: str) -> ProviderCatalog
```

HTTP: `GET f'/api/v1/{instance_id}/providers'`.

<a id="api-cruxibleclient-install-provider"></a>

### `CruxibleClient.install_provider`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
install_provider(
    instance_id: str,
    request: ProviderInstallRequest,
) -> ProviderInstallResult
```

HTTP: `POST f'/api/v1/{instance_id}/providers/install'`.

<a id="api-cruxibleclient-propose-document"></a>

### `CruxibleClient.propose_document`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
propose_document(
    instance_id: str,
    *,
    shell: Mapping[str, Any],
    proposal_name: str,
    source_compilation_digest: str | None = None,
    base: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
    dry_run: bool | None = None,
    at: str | None = None,
    accept: AuthoringAccept = 'if_allowed',
) -> contracts.ProposalInspection
```

HTTP: `POST f'/api/v1/{instance_id}/documents/proposals'`.

<a id="api-cruxibleclient-propose-compiler-upgrade"></a>

### `CruxibleClient.propose_compiler_upgrade`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
propose_compiler_upgrade(
    instance_id: str,
    *,
    target: CompilerCoordinate | None = None,
    base: AcceptedCoordinate | contracts.AcceptedCoordinate | None = None,
    proposal_name: str | None = None,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.ProposalInspection
```

HTTP: `POST f'/api/v1/{instance_id}/compiler/proposals'`.

<a id="api-cruxibleclient-propose-principal-change"></a>

### `CruxibleClient.propose_principal_change`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
propose_principal_change(
    instance_id: str,
    *,
    principal: Mapping[str, Any],
    proposal_name: str,
    base: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.ProposalInspection
```

HTTP: `POST f'/api/v1/{instance_id}/principals/proposals'`.

<a id="api-cruxibleclient-whoami"></a>

### `CruxibleClient.whoami`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
whoami(instance_id: str) -> contracts.WhoAmI
```

HTTP: `GET f'/api/v1/{instance_id}/whoami'`.

<a id="api-cruxibleclient-head"></a>

### `CruxibleClient.head`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
head(
    instance_id: str,
    *,
    at: contracts.AcceptedCoordinate | Mapping[str, Any] | str | None = None,
) -> contracts.Head
```

HTTP: `GET f'/api/v1/{instance_id}/head'`. The accepted head (or the coordinate `at` names) as `Head` `{instance, coordinate, generation}` and nothing else: the cheapest read, which `Cruxible.refresh()` uses in place of `orient`.

<a id="api-cruxibleclient-orient"></a>

### `CruxibleClient.orient`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
orient(
    instance_id: str,
    *,
    kind: str | None = None,
    section: contracts.OrientSection | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    at: contracts.AcceptedCoordinate | Mapping[str, Any] | str | None = None,
    evaluation_time: str | None = None,
    surface: contracts.OrientSurface = 'sdk',
    caller_tools: Sequence[str] | None = None,
    vocabulary_at: str | None = None,
) -> contracts.OrientResult
```

HTTP: `GET f'/api/v1/{instance_id}/orient'`. `at` is an accepted coordinate or one accepted generation's Git OID; `surface` picks how `next` suggestions are written (`mcp`, `cli` or `sdk`).

<a id="api-cruxibleclient-list-proposals"></a>

### `CruxibleClient.list_proposals`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
list_proposals(
    instance_id: str,
    *,
    status: Literal['open', 'awaiting_readmit', 'settled', 'incomplete'] | None = None,
    limit: int | None = None,
    cursor: str | None = None,
) -> contracts.ProposalList
```

HTTP: `GET f'/api/v1/{instance_id}/proposals'`.

<a id="api-cruxibleclient-resolve-proposal-selector"></a>

### `CruxibleClient.resolve_proposal_selector`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
resolve_proposal_selector(
    instance_id: str,
    selector: str,
) -> contracts.ProposalSelectorResult
```

HTTP: `GET f'/api/v1/{instance_id}/proposal-selector'`.

<a id="api-cruxibleclient-readmit-proposal"></a>

### `CruxibleClient.readmit_proposal`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
readmit_proposal(
    instance_id: str,
    proposal_id: str,
    *,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.ProposalReadmitResult
```

HTTP: `POST f'/api/v1/{instance_id}/proposals/{proposal_id}/readmit'`.

<a id="api-cruxibleclient-withdraw-proposal"></a>

### `CruxibleClient.withdraw_proposal`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
withdraw_proposal(
    instance_id: str,
    proposal_id: str,
    *,
    reason: str,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.ProposalWithdrawResult
```

HTTP: `POST f'/api/v1/{instance_id}/proposals/{proposal_id}/withdraw'`.

<a id="api-cruxibleclient-reject-proposal"></a>

### `CruxibleClient.reject_proposal`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
reject_proposal(
    instance_id: str,
    proposal_id: str,
    *,
    reason: str,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.ProposalRejectResult
```

HTTP: `POST f'/api/v1/{instance_id}/proposals/{proposal_id}/reject'`. A
reviewer (`graph_write`) rejects another actor's open or stale proposal, as
`cruxible proposal reject`; `Proposal.reject(reason)` is the same call on the
`Cruxible` SDK.

<a id="api-cruxibleclient-review-proposal"></a>

### `CruxibleClient.review_proposal`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
review_proposal(
    instance_id: str,
    proposal_id: str,
    *,
    include_body: bool | None = None,
    workspace_observation: Mapping[str, Any] | None = None,
    item_reasons_after: str | None = None,
    item_reasons_limit: int | None = None,
    detail: bool = False,
    summary_after: str | None = None,
    summary_group: str | None = None,
    rows_after: str | None = None,
    rows_limit: int = 5,
    groups_limit: int = 5,
    findings_after: str | None = None,
    changes_from: int = 0,
    definitions_from: int = 0,
    groups: bool = True,
) -> contracts.ProposalReviewResponse
```

Without `detail`, a `ProposalReviewSummary`: the value changes (`changes`,
each a write's `ChangeOutcome` with its role, citations and cited text),
`change_counts`, and `definitions` (typed blocks for a Line, ProcedureMandate,
Runbook and Trigger), paged by `changes_from` / `definitions_from` (a page's
`changes_next` / `definitions_next`); `groups=False` leaves out the stored
fields grouped by kind. `str(summary)` is the text `cruxible proposal review`
prints. With `detail=True`, the full `ProposalReview`.

HTTP: `POST f'/api/v1/{instance_id}/proposals/{proposal_id}/review'`.

<a id="api-cruxibleclient-prepare-approval"></a>

### `CruxibleClient.prepare_approval`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
prepare_approval(
    instance_id: str,
    proposal_id: str,
    *,
    signer_id: str,
    include_body: bool = False,
    reviewed_candidate_digest: str | None = None,
) -> contracts.ApprovalChallenge
```

HTTP: `POST f'/api/v1/{instance_id}/proposals/{proposal_id}/approval-challenge'`. The statement to sign;
`reviewed_candidate_digest` binds it to the candidate the signer reviewed, and
any other candidate is refused.

<a id="api-cruxibleclient-submit-approval"></a>

### `CruxibleClient.submit_approval`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
submit_approval(
    instance_id: str,
    proposal_id: str,
    *,
    attestation: Mapping[str, Any],
    hold: bool = False,
    reviewed_candidate_digest: str | None = None,
) -> contracts.ProposalApprovalResult
```

Submit one approval; the daemon activates a candidate it completes.
``hold=True`` signs only and leaves activation to someone else.
`reviewed_candidate_digest` binds the approval to the candidate the signer
reviewed: a proposal proposed again at the head since is refused
(`cruxible.approval.reviewed_candidate_changed`), naming its successor and
whether its members are identical, and nothing is signed.

HTTP: `POST f'/api/v1/{instance_id}/proposals/{proposal_id}/approvals'`.

<a id="api-cruxibleclient-approve-proposal"></a>

### `CruxibleClient.approve_proposal`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
approve_proposal(
    instance_id: str,
    proposal_id: str,
    *,
    signer_id: str,
    signer: Callable[[dict[str, Any]], Mapping[str, Any]],
    include_body: bool = False,
    hold: bool = False,
) -> contracts.ProposalApprovalResult
```

<a id="api-cruxibleclient-activate-proposal"></a>

### `CruxibleClient.activate_proposal`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
activate_proposal(
    instance_id: str,
    proposal_id: str,
) -> contracts.ProposalActivationResult
```

HTTP: `POST f'/api/v1/{instance_id}/proposals/{proposal_id}/activate'`.

<a id="api-cruxibleclient-read-capture"></a>

### `CruxibleClient.read_capture`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
read_capture(instance_id: str, request: CaptureReadRequest) -> CaptureRead
```

HTTP: `POST f'/api/v1/{instance_id}/captures/read'`.

<a id="api-cruxibleclient-source-context"></a>

### `CruxibleClient.file_context`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
file_context(
    instance_id: str,
    *,
    documents: Sequence[str] | None = None,
) -> contracts.FileContext
```

HTTP: `GET f'/api/v1/{instance_id}/files/context'`.

<a id="api-cruxibleclient-check-source-bundle"></a>

### `CruxibleClient.check_file_bundle`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
check_file_bundle(
    instance_id: str,
    *,
    bundle: Mapping[str, Any],
) -> contracts.FileCheckResult
```

HTTP: `POST f'/api/v1/{instance_id}/files/check'`.

<a id="api-cruxibleclient-propose-source-bundle"></a>

### `CruxibleClient.propose_file_bundle`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
propose_file_bundle(
    instance_id: str,
    *,
    bundle: Mapping[str, Any],
    file: str,
    proposal_name: str,
    dry_run: bool | None = None,
    at: str | None = None,
    accept: AuthoringAccept = 'if_allowed',
) -> contracts.ProposalInspection
```

HTTP: `POST f'/api/v1/{instance_id}/files/proposals'`.

<a id="api-cruxibleclient-propose-builtin-claim-type"></a>

### `CruxibleClient.propose_builtin_claim_type`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
propose_builtin_claim_type(
    instance_id: str,
    *,
    builtin: BuiltinClaimTypeName,
    proposal_name: str,
    base: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
    dry_run: bool | None = None,
    at: str | None = None,
    accept: AuthoringAccept = 'if_allowed',
) -> contracts.ClaimTypeInputProposalResult
```

HTTP: `POST f'/api/v1/{instance_id}/claim-types/proposals'`.
Builtin adoption sends only its declared name; the daemon supplies the exact
builtin definition. User definitions use typed ClaimType input, with an optional
base coordinate. Raw ClaimType envelopes are refused.

<a id="api-cruxibleclient-propose-claim-type-input"></a>

### `CruxibleClient.propose_claim_type_input`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
propose_claim_type_input(
    instance_id: str,
    *,
    input: Mapping[str, Any],
    proposal_name: str,
    base: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
    dry_run: bool | None = None,
    at: str | None = None,
    accept: AuthoringAccept = 'if_allowed',
) -> contracts.ClaimTypeInputProposalResult
```

HTTP: `POST f'/api/v1/{instance_id}/claim-types/proposals'`.

<a id="api-cruxibleclient-migrate-claim-type"></a>

### `CruxibleClient.migrate_claim_type`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
migrate_claim_type(
    instance_id: str,
    *,
    request: Mapping[str, Any],
) -> contracts.ClaimTypeMigrationResponse
```

HTTP: `POST f'/api/v1/{instance_id}/claim-types/migrations'`.

<a id="api-cruxibleclient-set"></a>

### `CruxibleClient.set`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
set(instance_id: str, *, request: SetRequest) -> WriteOutcome
```

HTTP: `POST f'/api/v1/{instance_id}/set'`. A refused write is an
outcome (`status: refused`), not an HTTP error.

<a id="api-cruxibleclient-retire"></a>

### `CruxibleClient.retire`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
retire(instance_id: str, *, request: RetireRequest) -> WriteOutcome
```

HTTP: `POST f'/api/v1/{instance_id}/retire'`.

<a id="api-cruxibleclient-write"></a>

### `CruxibleClient.write`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
write(instance_id: str, *, request: WriteRequest) -> WriteOutcome
```

HTTP: `POST f'/api/v1/{instance_id}/write'`.

<a id="api-cruxibleclient-append-claim-attestation"></a>

### `CruxibleClient.append_claim_attestation`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
append_claim_attestation(
    instance_id: str,
    *,
    request: ClaimAttestationAppendRequest,
) -> ClaimAttestationAppendResult
```

HTTP: `POST f'/api/v1/{instance_id}/claim-attestations'`.

<a id="api-cruxibleclient-list-predictions"></a>

### `CruxibleClient.list_predictions`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
list_predictions(
    instance_id: str,
    *,
    request: contracts.ResolutionContractsRequest,
) -> contracts.ResolutionContractsResult
```

HTTP: `POST f'/api/v1/{instance_id}/predictions/query'`.

<a id="api-cruxibleclient-predict"></a>

### `CruxibleClient.predict`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
predict(
    instance_id: str,
    *,
    request: contracts.PredictRequest,
) -> contracts.PredictResult
```

HTTP: `POST f'/api/v1/{instance_id}/predictions'`.

<a id="api-cruxibleclient-settle-prediction"></a>

### `CruxibleClient.settle_prediction`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
settle_prediction(
    instance_id: str,
    prediction_id: str,
    *,
    request: contracts.SettleRequest,
) -> contracts.SettleResult
```

HTTP: `POST f'/api/v1/{instance_id}/predictions/{prediction_id}/settlements'`.

<a id="api-cruxibleclient-run-internal-action"></a>

### `CruxibleClient.run_internal_action`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
run_internal_action(
    instance_id: str,
    *,
    request: contracts.ActionRunRequest,
) -> contracts.ActionRunResult
```

Fires one registered internal action by hand, outside any Trigger's
schedule: `floor.refresh`, `evidence.sweep` or `prediction.anchor_retry`
(`curation.detect` is not served in this release and refuses). The fire is appended to the same trigger journal a
Trigger's own schedule writes to, so the daemon's normal consumer runner
picks it up and runs it exactly as a scheduled fire; an unregistered action
name is refused. `request.wait` starts and runs no work itself: it only
waits, bounded by `request.wait_timeout_seconds`, until the owning part's
own recorded progress shows this fire processed, and reports what it found
in the result's `outcome` (`completed`, `timed_out` -- the fire stays
queued and still runs normally -- or `not_supported` for a part that
exposes no completion cursor).

HTTP: `POST f'/api/v1/{instance_id}/actions/run'`.

<a id="api-cruxibleclient-get-authoring-intent"></a>

### `CruxibleClient.get_authoring_intent`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
get_authoring_intent(
    instance_id: str,
    intent_id: str,
) -> contracts.AuthoringIntentViewRecord
```

HTTP: `GET f'/api/v1/{instance_id}/authoring/intents/{intent_id}'`.

<a id="api-cruxibleclient-list-pending-authoring-intents"></a>

### `CruxibleClient.list_pending_authoring_intents`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
list_pending_authoring_intents(instance_id: str) -> contracts.AuthoringIntentListRecord
```

HTTP: `GET f'/api/v1/{instance_id}/authoring/intents'`.

<a id="api-cruxibleclient-compile-authoring"></a>

### `CruxibleClient.compile_authoring`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
compile_authoring(
    instance_id: str,
    *,
    payload: Mapping[str, Any],
    intent_id: str | None = None,
    reference_expectations: Sequence[Mapping[str, Any]] | None = None,
    program_stamp: Mapping[str, Any] | None = None,
) -> contracts.AuthoringPreflightResult
```

HTTP: `POST f'/api/v1/{instance_id}/authoring/compile'`.

The unstamped payload form remains in use by CLI `authoring bind` and MCP
`cruxible_authoring_bind`: both compile a locally bound selection payload
without an SDK program stamp. The stamped form requires
`reference_expectations` and `program_stamp` together and validates the stamp's
SDK version and contract snapshot. `compile_authoring` serves both forms;
`submit_authoring` serves only the stamped form. Tagless input compilation and
submission remain separate typed entry points. These forms are retained while
binding callers depend on the unstamped path.

<a id="api-cruxibleclient-compile-authoring-input"></a>

### `CruxibleClient.compile_authoring_input`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
compile_authoring_input(
    instance_id: str,
    *,
    input: Mapping[str, Any],
    intent_id: str | None = None,
) -> contracts.AuthoringPreflightResult
```

HTTP: `POST f'/api/v1/{instance_id}/authoring/compile'`.

<a id="api-cruxibleclient-submit-authoring-input"></a>

### `CruxibleClient.submit_authoring_input`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
submit_authoring_input(
    instance_id: str,
    *,
    input: Mapping[str, Any],
    intent_id: str | None = None,
    accept: AuthoringAccept = 'if_allowed',
) -> contracts.AuthoringSubmitResultRecord
```

Compile one tagless input and submit it in one call; with `intent_id`, revise
that staged intent first. HTTP: `POST f'/api/v1/{instance_id}/authoring/submit'`.

<a id="api-cruxibleclient-preview-authoring-input"></a>

### `CruxibleClient.preview_authoring_input`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
preview_authoring_input(
    instance_id: str,
    *,
    input: Mapping[str, Any],
) -> contracts.AuthoringPreflightResult
```

The preflight submitting this input would run, with every refusal; no intent is
saved. The result's `certificate` still carries an `intent_id`: it names the
transient intent of that one preflight, which `resume_intent` cannot read
(`cruxible.authoring.intent_not_found`) and which differs on every preview and
from the intent a later `submit_authoring_input` creates. HTTP: `POST f'/api/v1/{instance_id}/authoring/submit'` with `dry_run`.

<a id="api-cruxibleclient-preflight-authoring-intent"></a>

### `CruxibleClient.preflight_authoring_intent`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
preflight_authoring_intent(
    instance_id: str,
    intent_id: str,
) -> contracts.AuthoringPreflightResult
```

HTTP: `POST f'/api/v1/{instance_id}/authoring/intents/{intent_id}/preflight'`.

<a id="api-cruxibleclient-submit-authoring-intent"></a>

### `CruxibleClient.submit_authoring_intent`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
submit_authoring_intent(
    instance_id: str,
    intent_id: str,
    *,
    accept: AuthoringAccept = 'if_allowed',
) -> contracts.AuthoringSubmitResultRecord
```

HTTP: `POST f'/api/v1/{instance_id}/authoring/intents/{intent_id}/submit'`.

<a id="api-cruxibleclient-authoring-intent-status"></a>

### `CruxibleClient.authoring_intent_status`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
authoring_intent_status(
    instance_id: str,
    intent_id: str,
) -> contracts.CandidateStatusRecord
```

HTTP: `GET f'/api/v1/{instance_id}/authoring/intents/{intent_id}/status'`.

<a id="api-cruxibleclient-read-claim-batch"></a>

### `CruxibleClient.read_claim_batch`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
read_claim_batch(
    instance_id: str,
    *,
    request: ClaimReadBatchRequest,
) -> ClaimReadBatchResult
```

HTTP: `POST f'/api/v1/{instance_id}/claims/read-batch'`. SDK-internal: World reads (`World.prefetch` and `WorldSubject.claims`) and `Cruxible.read_whole_many` use it. `at` is the full accepted coordinate or one accepted generation's whole git oid (as a preview's `read_whole.at` names it: exactly, at the instance's SHA-1 or SHA-256 length, never a prefix); the result always names the full coordinate read.

<a id="api-cruxibleclient-get-batch"></a>

### `CruxibleClient.get_batch`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
get_batch(instance_id: str, *, request: GetBatchRequest) -> GetBatchResult
```

HTTP: `POST f'/api/v1/{instance_id}/get-batch'`. SDK-internal: several references read at one coordinate and one detail, so the SDK can read a whole vocabulary (every ClaimType envelope, for `world()`) in a few round trips. `GetBatchRequest` takes `refs` (1 to 64), `detail` (`summary` or `proof`, default `proof`), `at` and `evaluation_time`; every result answers the coordinate the first one resolved. Agents call `Cruxible.get` once per reference.

<a id="api-cruxibleclient-get-claim-backings"></a>

### `CruxibleClient.get_claim_backings`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
get_claim_backings(
    instance_id: str,
    *,
    claim_ids: Sequence[str],
    at: contracts.AcceptedCoordinate | Mapping[str, Any],
) -> ClaimBackingsResult
```

HTTP: `POST f'/api/v1/{instance_id}/claims/backings'`. SDK-internal, kept beside `read_claim_batch`.

<a id="api-cruxibleclient-procedure-readiness"></a>

### `CruxibleClient.procedure_readiness`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
procedure_readiness(
    instance_id: str,
    name: str,
    *,
    at: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
) -> contracts.ProcedureReadiness
```

HTTP: `GET f'/api/v1/{instance_id}/procedures/{name}/readiness'`. The SDK's
`Procedure` handle reads its definition and input contract through this route;
read how a Procedure runs with `get` (`runnable`).

<a id="api-cruxibleclient-run-procedure"></a>

### `CruxibleClient.run_procedure`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
run_procedure(
    instance_id: str,
    name: str,
    *,
    evaluation_time: str | None,
    at: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
    input: Any,
    parameters: Mapping[str, Any] | None = None,
    bindings: Mapping[str, str] | None = None,
    resolution_contract: contracts.ResolutionContractReference | None = None,
    trigger_event: contracts.TriggerEventReference | None = None,
) -> contracts.ProcedureRunState
```

HTTP: `POST f'/api/v1/{instance_id}/procedures/{name}/runs'`.

<a id="api-cruxibleclient-get-procedure-run"></a>

### `CruxibleClient.get_procedure_run`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
get_procedure_run(instance_id: str, run_id: str) -> contracts.ProcedureRunState
```

HTTP: `GET f'/api/v1/{instance_id}/procedure-runs/{run_id}'`.

<a id="api-cruxibleclient-measure-procedure"></a>

### `CruxibleClient.measure_procedure`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
measure_procedure(
    instance_id: str,
    name: str,
    *,
    request: contracts.ProcedureMeasureRequest,
) -> contracts.ProcedureMeasureResult
```

HTTP: `POST f'/api/v1/{instance_id}/procedures/{name}/measurements'`.

<a id="api-cruxibleclient-list-procedure-readings"></a>

### `CruxibleClient.list_procedure_readings`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
list_procedure_readings(
    instance_id: str,
    name: str,
    *,
    request: contracts.ProcedureReadingsRequest,
) -> contracts.ProcedureReadingsResult
```

HTTP: `POST f'/api/v1/{instance_id}/procedures/{name}/readings'`.

<a id="api-cruxibleclient-run-line"></a>

### `CruxibleClient.run_line`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
run_line(
    instance_id: str,
    line: str,
    *,
    occurrence_id: str | None,
    evaluation_time: str | None = None,
    resolution_contract: contracts.ResolutionContractReference | None = None,
    event: contracts.TriggerEventReference | None = None,
    repeat: bool = False,
    parameters: Mapping[str, Any] | None = None,
) -> contracts.ProcedureRunState
```

HTTP: `POST f'/api/v1/{instance_id}/lines/{line}/runs'`. One manual occurrence; see `Cruxible.line`.

<a id="api-cruxibleclient-preview-runbook"></a>

### `CruxibleClient.preview_runbook`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
preview_runbook(instance_id: str, runbook: str) -> RunbookPreview
```

What each step of an accepted Runbook can read, write, call, settle and
propose, from accepted definitions only, as `cruxible runbook preview NAME`;
nothing runs. HTTP: `GET f'/api/v1/{instance_id}/runbooks/{runbook}/preview'`.
`cx.runbook(name).preview()` is the same call on the `Cruxible` SDK. The result
is a typed model that prints as the CLI prints it: `print(preview)`, or walk
`preview.steps`.

<a id="api-cruxibleclient-run-runbook"></a>

### `CruxibleClient.run_runbook`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
run_runbook(instance_id: str, runbook: str) -> RunbookRunResult
```

Runs an accepted Runbook now, step by step, each Line as your manual run, as
`cruxible runbook run NAME`; it stops at the first step that fails or sends
writes to review. HTTP: `POST f'/api/v1/{instance_id}/runbooks/{runbook}/runs'`.
`cx.runbook(name).run()` is the same call on the `Cruxible` SDK.

<a id="api-cruxibleclient-next"></a>

### `CruxibleClient.next`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
next(
    instance_id: str,
    *,
    evaluation_time: str,
    access_profile: Mapping[str, Any],
    at: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
    expiring_within: Mapping[str, Any] | None = None,
    workspace_observation: Mapping[str, Any] | None = None,
    since_result_digest: str | None = None,
    at_attestation_head_digest: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    caller_surface: Literal['cli', 'mcp', 'sdk'] | None = None,
    caller_tools: Sequence[str] | None = None,
) -> contracts.NextResult
```

HTTP: `POST f'/api/v1/{instance_id}/next'`.

<a id="api-cruxibleclient-since"></a>

### `CruxibleClient.since`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
since(
    instance_id: str,
    *,
    generation: int,
    access_profile: Mapping[str, Any],
    at: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
    max_rows: int = 100,
    max_bytes: int = 65536,
    cursor: contracts.SinceCursor | Mapping[str, Any] | None = None,
) -> contracts.SinceResult
```

HTTP: `POST f'/api/v1/{instance_id}/since'`.

<a id="api-cruxibleclient-duplicates"></a>

### `CruxibleClient.duplicates`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
duplicates(instance_id: str, *, kind: str, limit: int | None = None, cursor: str | None = None) -> DuplicatesAuditResult
```

HTTP: `POST f'/api/v1/{instance_id}/duplicates'`. One page of the duplicates audit of one kind.

<a id="api-cruxibleclient-audit"></a>

### `CruxibleClient.audit`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
audit(
    instance_id: str,
    *,
    evaluation_time: str,
    access_profile: Mapping[str, Any],
    at: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
    claim_type_identities: tuple[str, ...] = (),
    subject_kinds: tuple[str, ...] = (),
    max_rows: int = 100,
    max_bytes: int = 65536,
    cursor: contracts.AuditCursor | Mapping[str, Any] | None = None,
) -> contracts.AuditResult
```

HTTP: `POST f'/api/v1/{instance_id}/audit'`.

<a id="api-cruxibleclient-resolve-coverage"></a>

### `CruxibleClient.resolve_coverage`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
resolve_coverage(
    instance_id: str,
    *,
    observations: Sequence[Mapping[str, Any]],
    at: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
    budget: Mapping[str, Any] | None = None,
    scan_budget: Mapping[str, Any] | None = None,
) -> contracts.CoverageResult
```

Resolve coverage for a batch of already-observed working sources.

The caller observes its own working set -- binding each path to a
declared logical source and hashing the bytes it actually read -- and
this call carries those observations. Coverage is delivered against
them; the daemon reads no client filesystem.

HTTP: `POST f'/api/v1/{instance_id}/coverage/resolve'`.

<a id="api-cruxibleclient-export-floor"></a>

### `CruxibleClient.export_floor`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
export_floor(
    instance_id: str,
    *,
    at: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
    include: Sequence[contracts.FloorExportPart] = (),
) -> contracts.FloorExport
```

HTTP: `POST f'/api/v1/{instance_id}/floor/export'`.

<a id="api-cruxibleclient-add-kit"></a>

### `CruxibleClient.add_kit`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
add_kit(instance_id: str, request: KitAddRequest) -> KitChangeResult
```

HTTP: `POST f'/api/v1/{instance_id}/kits'`.

Installing a kit is a CLI step: the `Cruxible` SDK has no kit method. Run
`cruxible kit add KIT_DIR` to preview and `cruxible kit add KIT_DIR --commit
--at OID` to install; the CLI reads the kit directory, stages the bundled
provider files and Document bodies in the daemon's body store, and installs
the providers before the definitions. This method is that last call: its
`KitAddRequest.bundle` comes from `read_kit_directory(path)` and must first
pass through `stage_kit_providers(client, instance_id, bundle)` (both in
`cruxible_client.kits`).

<a id="api-cruxibleclient-build-kit"></a>

### `CruxibleClient.build_kit`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
build_kit(instance_id: str, request: KitBuildRequest) -> KitBuildResult
```

HTTP: `POST f'/api/v1/{instance_id}/kits/build'`.

<a id="api-cruxibleclient-deliver-floor-now"></a>

### `CruxibleClient.deliver_floor_now`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
deliver_floor_now(
    instance_id: str,
    *,
    include: tuple[contracts.FloorExportPart, ...] = (),
    at: contracts.AcceptedCoordinate | None = None,
) -> contracts.FloorDeliveryResult
```

HTTP: `POST f'/api/v1/{instance_id}/floor/deliver-now'`.

<a id="api-cruxibleclient-disable-line"></a>

### `CruxibleClient.disable_line`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
disable_line(
    instance_id: str,
    line: str,
    *,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.LineEnablement
```

HTTP: `POST f'/api/v1/{instance_id}/lines/{line}/disable'`.

<a id="api-cruxibleclient-dispatch-line"></a>

### `CruxibleClient.dispatch_line`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
dispatch_line(
    instance_id: str,
    line: str,
    *,
    request: contracts.LineDispatchRequest,
) -> contracts.LineDispatchResult
```

HTTP: `POST f'/api/v1/{instance_id}/lines/{line}/dispatch'`.

<a id="api-cruxibleclient-enable-line"></a>

### `CruxibleClient.enable_line`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
enable_line(
    instance_id: str,
    line: str,
    *,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.LineEnablement
```

HTTP: `POST f'/api/v1/{instance_id}/lines/{line}/enable'`.

<a id="api-cruxibleclient-evaluate-line"></a>

### `CruxibleClient.evaluate_line`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
evaluate_line(
    instance_id: str,
    line: str,
    *,
    request: contracts.LineEvaluateRequest,
) -> contracts.LineEvaluateResult
```

HTTP: `POST f'/api/v1/{instance_id}/lines/{line}/evaluate'`.

<a id="api-cruxibleclient-floor-delta"></a>

### `CruxibleClient.floor_delta`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
floor_delta(
    instance_id: str,
    *,
    at: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
    base_generation: int | None = None,
    base_renderer: str | None = None,
) -> FloorDelta
```

What brings a floor at ``base_generation`` to ``at`` (default: head).

HTTP: `POST f'/api/v1/{instance_id}/floor/delta'`.

<a id="api-cruxibleclient-get"></a>

### `CruxibleClient.get`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
get(instance_id: str, *, request: GetRequest) -> GetResult
```

One governed thing by any reference form, values first; see ``detail``.

HTTP: `POST f'/api/v1/{instance_id}/get'`.

<a id="api-cruxibleclient-host-workspace-attach"></a>

### `CruxibleClient.host_workspace_attach`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
host_workspace_attach(
    instance_id: str,
    *,
    workspace_root: str,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.HostWorkspaceAttachResult
```

Attach the host to a Git worktree, initialized or not (local socket only).

HTTP: `POST f'/api/v1/{instance_id}/workspace-attach'`.

<a id="api-cruxibleclient-kit-status"></a>

### `CruxibleClient.kit_status`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
kit_status(instance_id: str) -> KitStatus
```

HTTP: `GET f'/api/v1/{instance_id}/kits'`.

<a id="api-cruxibleclient-query"></a>

### `CruxibleClient.query`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
query(
    instance_id: str,
    *,
    request: contracts.QueryRequest,
) -> contracts.QueryResultRecord
```

One page of a query answer; pass ``next_cursor`` back while ``truncated``.

HTTP: `POST f'/api/v1/{instance_id}/query'`.

<a id="api-cruxibleclient-remove-kit"></a>

### `CruxibleClient.remove_kit`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
remove_kit(instance_id: str, request: KitRemoveRequest) -> KitChangeResult
```

HTTP: `POST f'/api/v1/{instance_id}/kits/remove'`.

<a id="api-cruxibleclient-set-floor-delivery"></a>

### `CruxibleClient.set_floor_delivery`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
set_floor_delivery(
    instance_id: str,
    *,
    enabled: bool,
) -> contracts.HostWorkspaceRegistration
```

HTTP: `POST f'/api/v1/{instance_id}/workspace/floor-delivery'`.

<a id="api-cruxibleclient-submit-authoring"></a>

### `CruxibleClient.submit_authoring`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
submit_authoring(
    instance_id: str,
    *,
    payload: Mapping[str, Any],
    reference_expectations: Sequence[Mapping[str, Any]],
    program_stamp: Mapping[str, Any],
    intent_id: str | None = None,
    accept: AuthoringAccept = 'if_allowed',
) -> contracts.AuthoringSubmitResultRecord
```

Compile and submit in one request; the daemon preflights once, on submit.

HTTP: `POST f'/api/v1/{instance_id}/authoring/submit'`.

<a id="api-cruxibleclient-list-inbox"></a>

### `CruxibleClient.list_inbox`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
list_inbox(
    instance_id: str,
    *,
    line: str | None = None,
    status: contracts.InboxItemStatus | None = None,
    limit: int | None = None,
    cursor: str | None = None,
) -> contracts.InboxList
```

One page of Line inbox items, most recent first; follow `next_cursor`. As `cx.inbox().list(...)`. HTTP: `GET f'/api/v1/{instance_id}/inbox'`.

<a id="api-cruxibleclient-get-inbox-item"></a>

### `CruxibleClient.get_inbox_item`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
get_inbox_item(
    instance_id: str,
    item_id: str,
) -> contracts.InboxItem
```

One inbox item whole: envelope, payload as posted, and its latest dispositions, as `cx.inbox().get(item_id)`. HTTP: `GET f'/api/v1/{instance_id}/inbox/{item_id}'`.

<a id="api-cruxibleclient-ack-inbox-item"></a>

### `CruxibleClient.ack_inbox_item`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
ack_inbox_item(
    instance_id: str,
    item_id: str,
) -> contracts.InboxDispositionResult
```

Acknowledges one Line inbox item, as `cx.inbox().ack(item_id)`. HTTP: `POST f'/api/v1/{instance_id}/inbox/{item_id}/ack'`.

<a id="api-cruxibleclient-dismiss-inbox-item"></a>

### `CruxibleClient.dismiss_inbox_item`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
dismiss_inbox_item(
    instance_id: str,
    item_id: str,
    *,
    reason: str,
) -> contracts.InboxDispositionResult
```

Dismisses one Line inbox item with a recorded reason, as `cx.inbox().dismiss(item_id, reason=...)`. HTTP: `POST f'/api/v1/{instance_id}/inbox/{item_id}/dismiss'`.

<a id="api-cruxibleclient-link-inbox-item"></a>

### `CruxibleClient.link_inbox_item`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
link_inbox_item(
    instance_id: str,
    item_id: str,
    *,
    target: contracts.InboxLinkTarget,
) -> contracts.InboxDispositionResult
```

Links one Line inbox item to a proposal or an accepted Subject, as `cx.inbox().link(item_id, ...)`. HTTP: `POST f'/api/v1/{instance_id}/inbox/{item_id}/link'`.

<a id="api-cruxibleclient-backlinks"></a>

### `CruxibleClient.backlinks`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
backlinks(
    instance_id: str,
    *,
    request: BacklinksRequest,
) -> BacklinksResult
```

Every pointer into one Subject, ClaimType, Procedure or workspace section, as `Cruxible.backlinks`. HTTP: `POST f'/api/v1/{instance_id}/backlinks'`.

<a id="api-cruxibleclient-erase-capture"></a>

### `CruxibleClient.erase_capture`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
erase_capture(
    instance_id: str,
    request: CaptureEraseRequest,
) -> CaptureEraseResult
```

Erases one Capture's retained body, as `Cruxible.erase_capture`. It cannot be undone: it previews unless `request.dry_run` is false, and then commits only with `request.at`. HTTP: `POST f'/api/v1/{instance_id}/captures/erase'`.

<a id="api-cruxibleclient-dispose-procedure-resolution"></a>

### `CruxibleClient.dispose_procedure_resolution`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
dispose_procedure_resolution(
    instance_id: str,
    name: str,
    *,
    request: contracts.ProcedureResolutionDispositionRequest,
) -> contracts.ProcedureResolutionDispositionResult
```

Records an attributed reviewer judgment on a measurement resolution, as `Procedure.dispose_resolution`. HTTP: `POST f'/api/v1/{instance_id}/procedures/{name}/resolution-dispositions'`.

<a id="api-cruxibleclient-prepare-claim-attestation-evidence"></a>

### `CruxibleClient.prepare_claim_attestation_evidence`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
prepare_claim_attestation_evidence(
    instance_id: str,
    *,
    request: ClaimAttestationEvidenceRequest,
) -> ClaimAttestationEvidenceResult
```

The Captures an attestation will cite, made from write's evidence options; `Cruxible.attest` calls it before signing. HTTP: `POST f'/api/v1/{instance_id}/claim-attestations/evidence'`.

<a id="api-cruxibleclient-propose-capture-contract-input"></a>

### `CruxibleClient.propose_capture_contract_input`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
propose_capture_contract_input(
    instance_id: str,
    *,
    input: Mapping[str, Any],
    proposal_name: str,
    base: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
    dry_run: bool | None = None,
    at: str | None = None,
    accept: AuthoringAccept = 'if_allowed',
) -> contracts.ProposalInspection
```

Proposes a CaptureContract input or merge patch; lands when allowed. HTTP: `POST f'/api/v1/{instance_id}/capture-contracts/proposals'`.

<a id="api-cruxibleclient-open-capture-upload"></a>

### `CruxibleClient.open_capture_upload`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
open_capture_upload(
    instance_id: str,
    *,
    byte_length: int,
    sha256: str,
    filename: str,
) -> CaptureUploadSession
```

Opens an upload session for one file of exactly these bytes. HTTP: `POST f'/api/v1/{instance_id}/uploads'`.

<a id="api-cruxibleclient-put-capture-upload-part"></a>

### `CruxibleClient.put_capture_upload_part`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
put_capture_upload_part(
    instance_id: str,
    upload_id: str,
    part: int,
    content: bytes,
) -> CaptureUploadSession
```

Sends one part as raw octets (at most `UPLOAD_PART_SIZE` bytes). HTTP: `POST f'/api/v1/{instance_id}/uploads/{upload_id}/parts/{part}'`.

<a id="api-cruxibleclient-capture-upload-status"></a>

### `CruxibleClient.capture_upload_status`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
capture_upload_status(
    instance_id: str,
    upload_id: str,
) -> CaptureUploadSession
```

Reads one upload session's state. HTTP: `GET f'/api/v1/{instance_id}/uploads/{upload_id}'`.

<a id="api-cruxibleclient-complete-capture-upload"></a>

### `CruxibleClient.complete_capture_upload`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
complete_capture_upload(
    instance_id: str,
    upload_id: str,
    request: CaptureUploadCompleteRequest,
) -> CaptureUploadCompleteResult
```

Completes an upload session; the daemon runs the acquire Procedure on the staged file. HTTP: `POST f'/api/v1/{instance_id}/uploads/{upload_id}/complete'`.

<a id="api-cruxibleclient-upload-capture"></a>

### `CruxibleClient.upload_capture`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
upload_capture(
    instance_id: str,
    content: bytes,
    *,
    filename: str,
    procedure: str,
    input: Mapping[str, object] | None = None,
    input_path_field: str = 'relative_path',
    at: contracts.AcceptedCoordinate | None = None,
) -> CaptureUploadCompleteResult
```

Uploads a scan or log and reads it as a Capture through `procedure`: opens a session, sends each part of at most `UPLOAD_PART_SIZE` bytes, and completes it; the daemon runs the acquire Procedure on the staged file and deletes it.

<a id="api-cruxibleclient-move-provider"></a>

### `CruxibleClient.move_provider`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
move_provider(
    instance_id: str,
    request: ProviderMoveRequest,
) -> ProviderMoveResult
```

Moves Lines from one provider build to another, as `cruxible provider move`. HTTP: `POST f'/api/v1/{instance_id}/providers/move'`.

<a id="api-cruxibleclient-retire-provider"></a>

### `CruxibleClient.retire_provider`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py)

```text
retire_provider(
    instance_id: str,
    request: ProviderRetireRequest,
) -> ProviderRetireResult
```

Retires one provider build, as `cruxible provider retire`. HTTP: `POST f'/api/v1/{instance_id}/providers/retire'`.

## Errors and unsupported surfaces

| Family | Handling |
|---|---|
| SdkError | Local SDK refusal, also a ValueError/CoreError; inspect code and error-specific fields. |
| QueryNameError | A query named a kind, field or query that does not exist; `nearest` lists the closest valid names. |
| ClaimRoleNotPermittedError | A write or Claim named a role its ClaimType does not permit. |
| WholeValueUnavailable | `read_whole` or `read_whole_many` was given a `TruncatedText` that names no whole read (a plain query row cell, a write's `after`); or `read_whole_many` was given one Claim previewed at two generations, or a daemon that cannot pin a batched read to a git oid. |
| WriteRefusalError, ReadRefusalError | A served write or read refused; the outcome or refusal carries its code, nearest names and repair. |
| ReferenceKindError, LiteralValueTypeError, ExactContentTypeError | Wrong reference/object relationship; repair the typed authoring input. |
| AbsentSubject, ClaimValueError, SourceSelectionError | Missing vocabulary/Subject, invalid constrained value, or invalid source selection. |
| CapabilityNotServed | Explicit unsupported feature with capability, code, and repair. |
| ProcedureCompositionError | Contains `.preview`, including per-step errors and pending checks. |
| ApprovalReviewMismatch | Review/signing context does not match; obtain and inspect a new review rather than silently signing a changed candidate. |
| `CoreError` with `error_code` `cruxible.approval.reviewed_candidate_changed` | The reviewed proposal was proposed again at the head; nothing was signed. `exc.repair.arguments["proposal_id"]` names the successor to review and approve. `cruxible.approval.creator_forbidden` refuses a proposal's own author under independent approval. |
| SigningKeyError | `cx.signer(...)` found no key for the principal, or the key is not the one the instance holds for it; the message names the repair. |
| ProjectionMarkerError, ProjectionRepinError, ProjectionSyncError | Invalid/corrupt declaration, refused repin, or policy-enforced sync failure. |
| IncompatibleDaemonVersion | Client and daemon authoring contract snapshots differ: across release series every call refuses; within one `major.minor` series reads serve and writes refuse before sending. Upgrade deliberately. |
| ServerUnreachableError | Connection failure or timeout; a timed-out mutation may have completed. |
| AuthenticationError / PermissionDeniedError / typed daemon errors | Repair credentials, scope, authority, or the server’s structured refusal. |

`ClaimDraft.derived_by()` always raises the unavailable derivation-carry refusal.

Public wire models remain in `cruxible_client.contracts`; `model_fields`,
`model_json_schema()`, and model validation expose exact types, requiredness,
constraints, and discriminator vocabulary. A model existing in that namespace
does not mean the SDK currently serves its operation.

## Import and module index

The table lists every name in the package-root `__all__` and its defining
module. The following appendix indexes the remaining exported authoring utilities
and shared models. Source links resolve to the exact checked-out revision and
include constructor/validator definitions for request and response contracts.

| Root import | Definition / availability |
|---|---|
| `ApprovalReviewMismatch` | `cruxible_client.authoring.approval` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/approval.py) |
| `ReviewedProposal` | `cruxible_client.authoring.approval` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/approval.py) |
| `ApprovalSigner` | `cruxible_client.authoring.signing` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/signing.py) |
| `LocalEd25519ApprovalSigner` | `cruxible_client.authoring.signing` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/signing.py) |
| `AbsentSubject` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `AccessProfile` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `ActivationPolicy` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `ArtifactIdentity` | `cruxible_client.contracts.artifacts` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/artifacts.py) |
| `ArtifactLifecycle` | `cruxible_client.contracts.artifacts` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/artifacts.py) |
| `ArtifactPin` | `cruxible_client.contracts.artifacts` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/artifacts.py) |
| `CapabilityNotServed` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `Cardinality` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `CompactQuery` | `cruxible_client.authoring.compact_query` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/compact_query.py) |
| `CaptureRef` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `CaptureView` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `ClaimAdmissionPolicy` | `cruxible_client.contracts.policies` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policies.py) |
| `ClaimAttestationSigner` | `cruxible_client.authoring.attestations` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/attestations.py) |
| `ClaimRef` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `ClaimRole` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `ClaimTypeRef` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `ClaimResolutionPolicy` | `cruxible_client.contracts.policies` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policies.py) |
| `CruxibleClient` | `cruxible_client.transport.http` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/transport/http.py) |
| `Disposition` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `Duration` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `CanonicalDuration` | `cruxible_client.contracts.captures` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py) |
| `EffectivePeriod` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `ExactContent` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `ClaimRoleNotPermittedError` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `ExactContentTypeError` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `ClaimValueError` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `LiteralValue` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `LiteralValueTypeError` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `LocalEd25519ClaimAttestationSigner` | `cruxible_client.authoring.attestations` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/attestations.py) |
| `PendingClaimTypeRef` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `PendingSubjectRef` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `Cruxible` | `cruxible_client.authoring.sdk` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py) |
| `Prediction` | `cruxible_client.authoring.sdk` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py) |
| `PredictionSettlement` | `cruxible_client.authoring.sdk` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk.py) |
| `WorkspaceError` | `cruxible_client.contracts.workspace_layout` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/workspace_layout.py) |
| `observe_next_workspace` | `cruxible_client.authoring.workspace` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/workspace.py) |
| `ProcedureRef` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `ProcedureBudget` | `cruxible_client.contracts.procedures.models` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/models.py) |
| `ProcedureDefinition` | `cruxible_client.contracts.procedures.models` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/models.py) |
| `ProcedureHardCaps` | `cruxible_client.contracts.procedures.models` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/models.py) |
| `ProjectNode` | `cruxible_client.contracts.procedures.nodes` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py) |
| `QueryNameError` | `cruxible_client.authoring.compact_query` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/compact_query.py) |
| `QueryRef` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `QueryResult` | `cruxible_client.authoring.compact_query` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/compact_query.py) |
| `ReferentSensitivity` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `SlotRef` | `cruxible_client.contracts.write` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py) |
| `SourceRef` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `SubjectRef` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `TypedRef` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |
| `TransformNode` | `cruxible_client.contracts.procedures.nodes` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py) |
| `NoneValue` | `cruxible_client.contracts.write` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py) |
| `ProcedureSlot` | `cruxible_client.contracts.capabilities` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capabilities.py) |
| `ReadNode` | `cruxible_client.contracts.procedures.nodes` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py) |
| `ShownObject` | `cruxible_client.contracts.read_values` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/read_values.py) |
| `TruncatedText` | `cruxible_client.contracts.read_values` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/read_values.py) |
| `WholeValueUnavailable` | `cruxible_client.authoring.sdk_types` · [Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/sdk_types.py) |

### Module `cruxible_client.authoring.attestations`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/attestations.py)

#### `LocalClaimAttestationKeyUnavailable`

Key generation, custody, or public/private correspondence failed.

#### `PRINCIPAL_KEY_ENV`

Exported constant or type alias; exact value and admissible members are defined in the linked module.

#### `prepare_claim_attestation`

```text
prepare_claim_attestation(client: 'Any', instance_id: 'str', *, prepared: 'PreparedClaimAttestationRequest', signer: 'ClaimAttestationSigner') -> 'ClaimAttestation'
```

Bind and sign an exact accepted Claim without appending or accepting it.

#### `append_prepared_claim_attestation`

```text
append_prepared_claim_attestation(client: 'Any', instance_id: 'str', *, prepared: 'PreparedClaimAttestationRequest', signer: 'ClaimAttestationSigner') -> 'ClaimAttestationAppendResult'
```

#### `local_attestation_signer_from_environment`

```text
local_attestation_signer_from_environment(client: 'Any', instance_id: 'str', *, workspace_root: 'Path | None' = None) -> 'LocalEd25519ClaimAttestationSigner'
```

Resolve the authenticated actor and its local key without wire disclosure.

### Module `cruxible_client.authoring.bind`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/bind.py)

#### `AuthoringBindAnchorNotFoundError`

The requested anchor was absent from the selected file.

#### `AuthoringBindAmbiguityError`

The requested anchor identified multiple byte occurrences.

#### `AuthoringBindError`

A local Flow-A bind input could not produce one mechanical observation.

#### `bind_working_selection_input`

```text
bind_working_selection_input(input: 'ClaimInput', *, content: 'bytes', anchor: 'str', window_lines: 'int | None' = None, occurrence: 'int | None' = None) -> 'ClaimAuthoringPayload'
```

Observe local bytes for a decision-only working_selection Claim input.

### Module `cruxible_client.authoring.blocks`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/blocks.py)

#### `ParsedProjectionBlock`

ParsedProjectionBlock(source_id: 'str', block_id: 'str', stamp: 'ProjectionBlockStampAny | None', opening_start: 'int', opening_end: 'int', body_start: 'int', body_end: 'int', closing_end: 'int', body_digest: 'str')

#### `ProjectionIndependentEvidenceForbidden`

A citation's span lies inside a projection block: the client fast path.

Evidence never comes from a projection window, whatever the citation's role
or origin. The daemon refuses the same span with the same code at lowering
and at the citation gate; this raises before the wire so an author learns
it without a round trip.

#### `ProjectionMarkerError`

Base class for Cruxible protocol and storage refusals.

#### `ProjectionRepinError`

Base class for Cruxible protocol and storage refusals.

#### `ProjectionSyncError`

Base class for Cruxible protocol and storage refusals.

#### `assert_independent_projection_evidence`

```text
assert_independent_projection_evidence(*, source_id: 'str', content: 'bytes', start_byte: 'int', end_byte: 'int') -> 'None'
```

Refuse a span that touches any stamped block window in `content`.

Reads the windows with the evidence-side scanner rather than the page
parser: a cited source is evidence, not a projection page, so it is neither
held to the page ceilings nor refused for a marker defect of its own. A
capture with no marker bytes costs one substring search.

#### `frame_projection_block`

```text
frame_projection_block(*, stamp: 'ProjectionBlockStampAny', body: 'bytes', compact: 'bool' = False) -> 'bytes'
```

Mechanically frame accepted bytes and prove the one frozen marker grammar.

#### `parse_projection_blocks`

```text
parse_projection_blocks(content: 'bytes', *, source_id: 'str', allow_bootstrap: 'bool' = False, manifests: 'Mapping[str, bytes] | None' = None) -> 'tuple[ParsedProjectionBlock, ...]'
```

Parse one complete file using the stamp's frozen `source_id` identity.

#### `render_projection_opening`

```text
render_projection_opening(stamp: 'ProjectionBlockStampAny') -> 'bytes'
```

#### `repin_projection_block`

```text
repin_projection_block(client: 'CruxibleClient', instance_id: 'str', *, workspace: 'str | Path', file: 'str', block_id: 'str', claims: 'Sequence[str] | None' = None, queries: 'Sequence[tuple[str, Mapping[str, object]]] | None' = None, artifacts: 'Sequence[ArtifactIdentity] | None' = None, currency_policy: 'ProjectionCurrencyPolicy | None' = None, backing_digest: 'str | None' = None, evaluation_time: 'datetime', coordinate: 'AcceptedCoordinate | None' = None, body: 'bytes | None' = None, compact: 'bool' = True, render: 'bool' = False, dry_run: 'bool' = False) -> 'ProjectionBlockStamp'
```

Repin one block, optionally installing explicitly supplied agent-authored body bytes.

Omitted body preserves prose. Compact markers are the default; their manifests
are retained before the page write. Use a reviewed package Document
for ledger recovery.
The whole-file compare-and-swap preserves concurrent author edits.

#### `sync_projection_blocks`

```text
sync_projection_blocks(client: 'CruxibleClient', instance_id: 'str', *, workspace: 'str | Path', paths: 'Sequence[str | Path]' = (), all_files: 'bool' = False, check: 'bool' = False, detach_paths: 'Sequence[str | Path]' = (), observe_preimages: 'Callable[[Mapping[Path, bytes]], None] | None' = None) -> 'BlockSyncResult'
```

Check all dependencies without authoring prose. Only explicit detach edits files.

### Module `cruxible_client.authoring.context`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/context.py)

#### `ContextResolutionError`

A selected workspace or target layer is not a safe context source.

#### `WorkspaceBinding`

```text
tag: Literal['playbill-coverage-workspace-config-v1', 'playbill-coverage-workspace-config-v2'] = 'playbill-coverage-workspace-config-v1'
server_url: str | None = None
server_socket: str | None = None
instance_id: str | None = None
```

```text
attached: bool  (property)
```

The target-bearing subset of a workspace coverage configuration.

#### `ResolvedContext`

```text
server_url: str | None
server_socket: str | None
instance_id: str | None
transport_source: TargetSource
instance_source: TargetSource
workspace: Path
workspace_source: WorkspaceSource
workspace_binding_path: Path | None
workspace_attached: bool
warnings: tuple[str, ...] = ()
instance_transport_mismatch: str | None = None
```

Resolved workspace and independently sourced target components.

#### `TargetSource`

Exported constant or type alias; exact value and admissible members are defined in the linked module.

#### `WorkspaceSource`

Exported constant or type alias; exact value and admissible members are defined in the linked module.

#### `resolve_context`

```text
resolve_context(*, server_url: 'str | None' = None, server_socket: 'str | None' = None, instance_id: 'str | None' = None, workspace: 'str | Path | None' = None, remembered: 'Mapping[str, object] | None' = None, environ: 'Mapping[str, str] | None' = None, cwd: 'Path | None' = None, no_workspace: 'bool' = False, home: 'Path | None' = None) -> 'ResolvedContext'
```

Resolve explicit > environment > workspace > remembered context.

Transport and instance are selected independently. The workspace binding is
eligible only when its coverage config names both one transport and an
instance; incomplete coverage-only configs remain valid but do not retarget
commands.

### Module `cruxible_client.authoring.examples`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/examples.py)

#### `AUTHORING_EXAMPLE_FACTORIES`

Exported constant or type alias; exact value and admissible members are defined in the linked module.

#### `AUTHORING_EXAMPLE_NAMES`

Exported constant or type alias; exact value and admissible members are defined in the linked module.

#### `AuthoringExampleName`

Exported constant or type alias; exact value and admissible members are defined in the linked module.

#### `authoring_example`

```text
authoring_example(name: 'AuthoringExampleName', *, claim_id: 'str | None' = None, capture_digest: 'str | None' = None) -> 'AuthoringExample'
```

#### `change_set_example`

```text
change_set_example() -> 'ChangeSetInput'
```

Return one changeset carrying a mix of members that admit or refuse together.

One authoring surface is one changeset: a Subject, the ClaimType that
admits the statement, two Claims that read both, and one retirement all
lower once and generate once.

#### `claim_type_succession_example`

```text
claim_type_succession_example() -> 'ChangeSetInput'
```

Return one changeset that evolves a committed vocabulary in one generation.

The succession names the ClaimType it replaces and pins its exact current
digest; every member of that ClaimType's reverse-pin closure is
dispositioned in the same set -- one carried to the successor, one
tombstoned, one re-authored as the sibling Claim member that says it again
under the new vocabulary.

#### `claim_existing_capture_example`

```text
claim_existing_capture_example() -> 'ClaimInput'
```

#### `claim_flow_a_example`

```text
claim_flow_a_example() -> 'ClaimInput'
```

#### `claim_revision_example`

```text
claim_revision_example() -> 'ClaimInput'
```

Revise one accepted Claim: the same statement slot, a new generation of it.

`revises` names the Claim ID the revision replaces. Omitting it states a new
Claim instead, with its own freshly minted ID.

#### `claim_self_source_example`

```text
claim_self_source_example() -> 'ClaimInput'
```

#### `claim_subject_relation_example`

```text
claim_subject_relation_example() -> 'ClaimInput'
```

#### `document_example`

```text
document_example() -> 'DocumentShell'
```

#### `approval_policy_example`

```text
approval_policy_example() -> 'ApprovalPolicyInput'
```

#### `procedure_example`

```text
procedure_example() -> 'ProcedureInput'
```

#### `procedure_mandate_example`

```text
procedure_mandate_example() -> 'ProcedureMandateInput'
```

A propose grant over the `--example procedure` Procedure, within its caps.

Only a Line that proposes or settles needs a mandate; an observe-only Line
(like the example Procedure's) runs without one.

#### `line_example`

```text
line_example() -> 'LineInput'
```

A Line over the `--example procedure` Procedure.

That Procedure has no Source nodes, so the Line names no acquisition
policy, and its input contract is empty, so `parameters` is `{}`. It only
observes, so it runs without a ProcedureMandate. With no Trigger aimed at it
it runs when run explicitly; `--example trigger` schedules it.

#### `trigger_example`

```text
trigger_example() -> 'TriggerInput'
```

A Trigger that runs the `--example line` Line hourly, on the hour, in UTC.

Cron expressions are evaluated in UTC; convert local times first (09:00 New
York in winter is 14:00 UTC). Name `line_name` or `action`, never both; an
internal action takes `cadence` or `cron` only in this version. Nothing fires
before the Trigger is accepted.

#### `query_claims_by_type_example`

```text
query_claims_by_type_example() -> 'QueryDefinitionInput'
```

Return a governed query template for current supported work-item status.

#### `subject_example`

```text
subject_example() -> 'SubjectInput'
```

### Module `cruxible_client.authoring.page_writes`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/page_writes.py)

#### `PageWriteError`

A workspace page could not be replaced exactly as it was read.

#### `replace_page_file`

```text
replace_page_file(path: 'Path', *, expected: 'bytes', replacement: 'bytes') -> 'None'
```

Durably replace one exact preimage without overwriting a concurrent edit.

### Module `cruxible_client.authoring.projection_manifests`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/projection_manifests.py)

#### `load_projection_manifests`

```text
load_projection_manifests(workspace: 'Path', content: 'bytes') -> 'dict[str, bytes]'
```

#### `retain_local_manifests`

```text
retain_local_manifests(workspace: 'Path', manifests: 'Mapping[str, bytes]') -> 'None'
```

### Module `cruxible_client.authoring.seed`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/seed.py)

#### `SEED_BODY_DIRECTORY`

Exported constant or type alias; exact value and admissible members are defined in the linked module.

#### `SEED_BUNDLE_DIGEST_DOMAIN`

Exported constant or type alias; exact value and admissible members are defined in the linked module.

#### `SEED_GROUP_OPERATION_DIGEST_DOMAIN`

Exported constant or type alias; exact value and admissible members are defined in the linked module.

#### `SEED_ENTRY_DIRECTORIES`

Exported constant or type alias; exact value and admissible members are defined in the linked module.

#### `SEED_GROUP_OPERATIONS`

Exported constant or type alias; exact value and admissible members are defined in the linked module.

#### `SeedBundleEntry`

```text
tag: Literal['playbill-seed-bundle-entry-v1'] = 'playbill-seed-bundle-entry-v1'
path: str
kind: SeedEntryKind
identity: str
payload: dict[str, Any]
```

One authoring JSON, named by the identity its grouping turns on.

#### `SeedBundleError`

A bundle could not be read, or could not be legally grouped.

#### `SeedCarriedEntry`

```text
tag: Literal['playbill-seed-carried-entry-v1'] = 'playbill-seed-carried-entry-v1'
path: str
kind: SeedEntryKind
identity: str
carried_by: str
```

One bundle entry that needs no proposal because a Claim already carries it.

#### `SeedEntryKind`

Exported constant or type alias; exact value and admissible members are defined in the linked module.

#### `SeedPlan`

```text
tag: Literal['playbill-seed-plan-v1'] = 'playbill-seed-plan-v1'
proposal_name: str
body_paths: tuple[str, ...] = ()
groups: tuple[SeedProposalGroup, ...] = ()
carried: tuple[SeedCarriedEntry, ...] = ()
```

```text
group_ids: tuple[str, ...]  (property)
```

```text
group(group_id: str) -> SeedProposalGroup
```

The whole grouping, before a byte is stored or a proposal is opened.

Deterministic in the bundle's bytes alone: no clock, no accepted state, no
instance. That is what lets `--plan` answer offline and lets a run manifest
pin `plan_digest` as evidence that two arms seeded the same world.

#### `SeedPlanResult`

```text
tag: Literal['playbill-seed-plan-result-v1'] = 'playbill-seed-plan-result-v1'
plan: SeedPlan
plan_digest: str
rendered: tuple[str, ...]
```

The typed result of offline seed planning: the complete plan, its digest, and
its rendered explanation. It does not indicate that the plan was submitted.

#### `SeedProposalGroup`

```text
tag: Literal['playbill-seed-proposal-group-v1'] = 'playbill-seed-proposal-group-v1'
group_id: str
proposal_slug: str
kind: SeedEntryKind
operation: str
entry_paths: tuple[str, ...] = Field(min_length=1)
rationale: str
```

One proposal the plan will submit, and the reason it is exactly one.

#### `plan_seed_bundle`

```text
plan_seed_bundle(files: 'Mapping[str, bytes]', *, proposal_name: 'str') -> 'SeedPlan'
```

Group one bundle into the fewest proposals its own closures allow.

#### `plan_seed_directory`

```text
plan_seed_directory(root: 'Path', *, proposal_name: 'str') -> 'SeedPlanResult'
```

#### `proposal_slug`

```text
proposal_slug(group_id: 'str') -> 'str'
```

Fold one group id into the seed-plan v1 presentation-slug grammar.

A group id names an artifact and is written for a person to select --
`query_definition:project.work_items`. The v1 plan retains its short slug for
byte compatibility and human display, but proposal refs are now machine-owned
content addresses from :func:`seed_group_proposal_name`.

#### `read_seed_bundle`

```text
read_seed_bundle(files: 'Mapping[str, bytes]') -> 'tuple[SeedBundleEntry, ...]'
```

Read a bundle's files into typed, byte-sorted entries.

`files` is keyed by bundle-relative POSIX path. A file outside the known
directories refuses rather than being ignored: silently skipping part of a
bundle would make "this bundle was applied" untrue in a way nobody could see.

#### `read_seed_bundle_files`

```text
read_seed_bundle_files(root: 'Path') -> 'dict[str, bytes]'
```

Read one bundle without following symlinks or escaping its root.

#### `render_seed_plan`

```text
render_seed_plan(plan: 'SeedPlan') -> 'tuple[str, ...]'
```

The human rendering: what will be proposed, in order, and what rides along.

#### `seed_group_operation_digest`

```text
seed_group_operation_digest(plan: 'SeedPlan', group: 'SeedProposalGroup') -> 'Sha256Value'
```

Bind one planned group to its exact, name-independent bundle content.

#### `seed_group_proposal_name`

```text
seed_group_proposal_name(plan: 'SeedPlan', group: 'SeedProposalGroup') -> 'str'
```

Return the machine-owned proposal-ref leaf for one seed operation.

#### `seed_plan_digest`

```text
seed_plan_digest(plan: 'SeedPlan') -> 'Sha256Value'
```

Digest the plan, so a run manifest can pin the world it seeds.

### Module `cruxible_client.authoring.source_map`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/source_map.py)

#### `DiagnosticSourceMap`

```text
entries: tuple[SourceMapEntry, ...]
```

```text
locate(emitted_path: str) -> CallSite | None
```

DiagnosticSourceMap(entries: 'tuple[SourceMapEntry, ...]')

#### `capture_keyword_sites`

```text
capture_keyword_sites(operation: 'str', *, stacklevel: 'int' = 1) -> 'dict[str, CallSite]'
```

Locate keyword expressions in the smallest call spanning the caller line.

#### `entries_for_keywords`

```text
entries_for_keywords(*, builder: 'str', emitted: 'dict[str, tuple[str, ...]]', sites: 'dict[str, CallSite]') -> 'tuple[SourceMapEntry, ...]'
```

### Module `cruxible_client.authoring.files`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/files.py)

#### `WorkspaceFileError`

Local catalog paths or aliases are not a valid compilation request.

#### `compile_client_file_context`

```text
compile_client_file_context(client: 'FileContextClient', instance_id: 'str', *, catalog: 'FileCatalog', repository_root: 'Path', aliases: 'Mapping[str, Path]') -> 'FileCompilationBundle'
```

Read local bytes against path-free accepted context from the daemon.

#### `load_file_catalog`

```text
load_file_catalog(portable_path: 'Path', local_path: 'Path | None') -> 'FileCatalog'
```

#### `mapped_root_aliases`

```text
mapped_root_aliases(values: 'Mapping[str, Path]') -> 'dict[str, Path]'
```

#### `root_aliases`

```text
root_aliases(values: 'Iterable[str]') -> 'dict[str, Path]'
```

### Module `cruxible_client.authoring.workspace`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/workspace.py)

#### `WorkspaceAttachmentError`

Daemon registration and the requested client workspace disagree.

#### `WorkspaceError`

A client workspace or exported floor failed deterministic validation.

#### `configured_floor_path`

```text
configured_floor_path(workspace: 'str | Path') -> 'str | None'
```

Return the declared v2 floor path, or `None` when absent/unconfigured.

#### `observe_next_workspace`

```text
observe_next_workspace(workspace: 'str | Path') -> 'dict[str, object]'
```

Observe the configured floor and every resolvable installed catalog file.

The daemon compares `installed_coordinate` with its resolved coordinate.  Therefore
the local `stale` spelling produced without a daemon coordinate is only a transport
hint; it cannot manufacture a stale or current queue item. Invalid catalogs leave
sources unobserved; individual unavailable sources are omitted from an otherwise
valid observation so the daemon can explain each accepted citation separately.

#### `observe_next_workspace_with_coverage`

```text
observe_next_workspace_with_coverage(client: '_CoverageClient', instance_id: 'str', workspace: 'str | Path', *, observation: 'Mapping[str, object] | None' = None, coordinate: 'contracts.AcceptedCoordinate | Mapping[str, Any] | None' = None, access_profile: 'Mapping[str, Any] | None' = None, resolve_coordinate: 'Callable[[], contracts.AcceptedCoordinate] | None' = None) -> 'tuple[dict[str, object], contracts.AcceptedCoordinate | None]'
```

Enrich next with one existing, coordinate-bound coverage-scanner read.

This adapter never searches source bytes. Every accepted occurrence comes
from the existing server coverage card; the local slice check only verifies
that card against the exact bytes it previously sent to the sole scanner.

#### `observe_projection_coverage`

```text
observe_projection_coverage(workspace: 'str | Path', *, coordinate: 'contracts.AcceptedCoordinate | Mapping[str, Any]') -> 'dict[str, object] | None'
```

Build bounded, coordinate-bound proof of configured local projections.

A valid catalog completely describes Procedure projection intent. Claim
coverage is complete only when every Document source can be read and its
complete marker set parses. Missing or malformed evidence removes that
kind from `complete_kinds` instead of manufacturing absence.

#### `record_floor_output`

```text
record_floor_output(workspace: 'str | Path', *, instance_id: 'str', server_url: 'str | None' = None, server_socket: 'str | None' = None, include: 'Sequence[contracts.FloorExportPart]' = ()) -> 'Path'
```

Record the fixed floor output while preserving safe existing coverage fields.

#### `refresh_workspace_floor`

```text
refresh_workspace_floor(client: '_FloorClient', instance_id: 'str', *, workspace: 'str | Path', at: 'contracts.AcceptedCoordinate | None' = None) -> 'contracts.FloorRefreshResult'
```

Refresh only the local floor and report the coordinate actually written.

A pinned request refuses a mismatched export before touching local files.
No projection prose or declaration changes.

#### `validate_workspace_config_write`

```text
validate_workspace_config_write(workspace: 'str | Path', *, instance_id: 'str | None', server_url: 'str | None' = None, server_socket: 'str | None' = None, replace: 'bool' = False) -> 'None'
```

Refuse a differing config before a host or init request mutates daemon state.

#### `verified_floor_files`

```text
verified_floor_files(export: 'contracts.FloorExport') -> 'dict[str, bytes]'
```

Verify the v2 envelope, manifest, inventory, and bytes.

#### `write_workspace_config`

```text
write_workspace_config(workspace: 'str | Path', *, instance_id: 'str', server_url: 'str | None' = None, server_socket: 'str | None' = None, replace: 'bool' = False) -> 'Path'
```

Attach one workspace target without ever accepting or persisting a secret.

### Module `cruxible_client.authoring.world_stub`

[Source](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/world_stub.py)

#### `STUB_HEADER_TAG`

Exported constant or type alias; exact value and admissible members are defined in the linked module.

#### `render_world_stub`

```text
render_world_stub(world: 'World') -> 'str'
```

Return the `.pyi` source for one world, byte-identical per coordinate.

#### `render_world_stub_for`

```text
render_world_stub_for(client: 'CruxibleClient', instance_id: 'str', *, workspace: 'str | Path') -> 'str'
```

Render the `.pyi` for one instance's accepted world over an open client.

The sanctioned entry point for a caller that holds a client rather than a
`Cruxible` -- the CLI leaf, and anything else outside this package -- so no
caller has to reach for a private constructor. The workspace is only the
root a relative source selection would resolve against; this reads nothing
from it, so a directory with no Cruxible workspace is fine.

### Contract model index

This is the public class index under `cruxible_client.contracts`, one line per
module, generated from the package. Open the linked model for its declared
fields, validation rules, enum values, and format. The high-level SDK's own
return and value fields are documented above; these links keep wire schema
definitions singular.

**`contracts.__init__`** - [GitWorkspaceNote](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [HostResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [HostWorkspaceRegistration](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [HostCompatibilityReason](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [HostInspection](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [RuntimeCredentialBootstrapResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [RuntimeCredentialMetadata](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [RuntimeCredentialResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [RuntimeCredentialListResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ProviderLaneStatus](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ConsumerStatus](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ServerInfoResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ServerRestartResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ServerStopResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [IsolatedExecutorRegistration](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [InitResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [CasObjectResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ProposalInspection](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ProposalListEntry](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ProposalList](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ProposalSelectorResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ProposalReadmitResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ProposalWithdrawResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ProposalRejectResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [WhoAmI](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [SemanticFieldValue](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [SemanticFieldDelta](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ReviewedMember](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ProjectionAdvisory](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ProjectionEvidence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ProposalReview](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ApprovalChallenge](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ApprovalReceipt](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ActivationReceipt](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [FloorRefreshResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [FileContext](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [FileCheckResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [InstanceDecommissionResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [LedgerMirror](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [LedgerMirrorCleared](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ClaimTypeLintWarning](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ClaimTypeProposalLint](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ClaimTypeInputProposalResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ClaimTypeMigrationPreflight](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ClaimTypeMigrationResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [CaptureAdmissionAccount](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ClaimViewRecord](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [CandidateStatusRecord](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [AuthoringIntentViewRecord](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [AuthoringExampleResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [AuthoringIntentListRecord](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [AuthoringPreflightResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [AuthoringSubmitResultRecord](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [BlockDeclareResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [BlockDepublishResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ProcedureReadiness](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [PolicyInForceList](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [ProcedureRunState](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [NextRepair](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [NextRepairRequirement](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [NextFinding](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [NextItem](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [NextHealth](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [NextStatus](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [NextResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [BlockObserveResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [AuditFactors](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [AuditEvidenceRef](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [AuditRow](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [AuditScope](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [AuditCoveredClaim](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [AuditCoverage](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [AuditCursor](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [AuditResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [SinceCursor](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [SinceRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [SinceRow](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [SinceResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [CoverageResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [FloorFile](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [FloorExport](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [WorkspaceFloorWriteResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [FloorDeliveryResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [FloorConsumerOutcome](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [FloorDeliverNowRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [FloorDeliveryRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [WorkspaceAttachResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [WorkspaceDetachResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [HostWorkspaceAttachResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py), [WorkspaceFloorStatus](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/__init__.py).

**`contracts.accepted_attestations`** - [AcceptedAttestationVerdictStatement](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/accepted_attestations.py), [AcceptedClaimAttestationEvidence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/accepted_attestations.py).

**`contracts.approval_policy`** - [ApprovalPolicyFormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/approval_policy.py), [ApprovalPolicy](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/approval_policy.py).

**`contracts.artifacts`** - [ArtifactIdentity](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/artifacts.py), [ArtifactPin](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/artifacts.py), [ArtifactRef](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/artifacts.py), [ArtifactLifecycle](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/artifacts.py), [GovernedArtifactProtocol](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/artifacts.py), [ArtifactPathKind](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/artifacts.py), [ArtifactKindRegistry](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/artifacts.py).

**`contracts.attestations`** - [ApprovalStatement](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/attestations.py), [ApprovalAttestation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/attestations.py), [ApprovalSubmission](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/attestations.py), [VerifiedApproval](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/attestations.py).

**`contracts.authoring.inputs`** - [LiteralObjectInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [SubjectObjectInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [ExactContentObjectInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [SelfSourceInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [WorkingSelectionInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [ExistingCaptureInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [ClaimDispositionInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [ClaimInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [ProcedureInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [SubjectInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [QueryDefinitionInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [ApprovalPolicyInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [ProcedureRuntimePolicyInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [ClaimTypeInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [ClaimTypeSuccessionInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [ClaimRetirementInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [ProcedureMandateInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [LineInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [TriggerInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [ChangeSetInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [AuthoringInputError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [CapabilityInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [ContractFieldInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [ContractInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [RunbookInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [SubjectKindInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py), [SubjectSuccessionInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/inputs.py).

**`contracts.authoring.models`** - [AuthoringReferenceExpectation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AuthoringSlotExpectation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AuthoringReferenceSuccessor](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AuthoringProgramOperation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AuthoringProgramStamp](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AuthoringExactContentObject](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AuthoringClaimStatement](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AuthoringExistingClaimDisposition](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [WorkingGitBlobCoordinate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [WorkingDigestCoordinate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [WorkingAnchorWindow](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [WorkingSelectionObservation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [SelfSourceBody](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [ExistingCaptureCitationSource](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [ClaimDependencyDrafts](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [ClaimDerivationBinding](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [ClaimAuthoringPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AuthoringArtifactReference](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AuthoringCandidateReference](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [ResolutionContractAuthoringPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AttestationAuthoringPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [SubjectAuthoringPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [QueryDefinitionAuthoringPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [ApprovalPolicyAuthoringPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [ProcedureRuntimePolicyAuthoringPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [MandateScopeAuthoring](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [MandateConditionAuthoring](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [ProcedureMandateAuthoringPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [CaptureContractAuthoringPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [LineAuthoringPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [TriggerAuthoringPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [ProcedureAuthoringPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [ClaimTypeAuthoringPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [ClaimTypeSuccessionDependent](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [ClaimTypeSuccessionMember](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [ClaimRetirementMember](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [ChangeSetAuthoringPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [RepairAlternative](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AuthoringDiagnostic](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [BlockedCheck](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [DiagnosticFrontierLimits](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [DiagnosticFrontier](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AcceptanceCondition](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [CandidateStatus](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [PreflightCertificate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [PreflightResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [ChangeSetClaimIdentity](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AuthoringIntent](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AuthoringIntentView](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AuthoringIntentList](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AuthoringIntentCompileRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AuthoringIntentPreflightRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AuthoringIntentSubmitRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AuthoringSubmitMember](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AuthoringSubmitResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [BlockSyncSuccessorCandidate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [BlockSyncReadRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [ProjectionDependencyIssue](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [BlockSyncReadResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [ProjectionCheckRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [ProjectionCheckResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [BlockSyncItem](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [BlockSyncResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [BlockDetachResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AuthoringNoneClaimObject](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [AuthoringCompileSubmitRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [ResolvedTriggerCaptureContract](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [RunbookAuthoringPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [RunbookStepAuthoring](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [CaptureLandingByNameSchedule](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [CaptureEventByNameWindow](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [WindowCloseAuthoringSchedule](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [SubjectKindAuthoringPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [CapabilityAuthoringPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [ContractAuthoringPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [SubjectCreationAuthoringPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [NoteAuthoringPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py), [SectionSelector](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring/models.py).

**`contracts.authoring_profiles`** - [AuthoringProfileError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring_profiles.py), [ClaimTypeProfileDefinition](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring_profiles.py), [ClaimTypeProfileInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring_profiles.py), [ClaimTypeExpansionEvidence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring_profiles.py), [ClaimTypeExpansionResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring_profiles.py).

**`contracts.candidates`** - [SemanticCandidate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/candidates.py), [DependencyProofReference](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/candidates.py), [LawEvaluationCoordinate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/candidates.py), [MemberLawEvaluation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/candidates.py), [CandidateMemberLawEvidence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/candidates.py), [ClosureProof](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/candidates.py), [CandidateRecord](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/candidates.py).

**`contracts.canonical`** - [Sha256Value](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/canonical.py), [BootstrapRoot](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/canonical.py), [ArtifactDigest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/canonical.py), [CandidateDigest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/canonical.py), [AcceptanceLawDigest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/canonical.py), [ApprovalDigest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/canonical.py), [ProposalDigest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/canonical.py), [SemanticDiffDigest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/canonical.py), [ChangeSetDigest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/canonical.py), [MerkleNodeDigest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/canonical.py), [SemanticMerkleRoot](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/canonical.py), [DependencyEdgeRoot](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/canonical.py), [SemanticRoot](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/canonical.py), [GenerationRoot](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/canonical.py), [LogicalDigest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/canonical.py), [CasDigest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/canonical.py).

**`contracts.capture_journal`** - [CaptureJournalError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capture_journal.py), [CaptureLandingEventV1](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capture_journal.py), [CaptureLandingEvent](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capture_journal.py), [CaptureCursor](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capture_journal.py), [InMemoryCaptureLandingJournal](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capture_journal.py).

**`contracts.capture_erasure`** - [CaptureErasureRecord](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capture_erasure.py), [CaptureEraseRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capture_erasure.py), [CaptureEraseResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capture_erasure.py), [CaptureEraseRefusedError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capture_erasure.py), [RecordedCaptureErasure](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capture_erasure.py).

**`contracts.capture_reads`** - [CaptureReadRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capture_reads.py), [CaptureRead](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capture_reads.py).

**`contracts.captures`** - [CaptureFormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CanonicalDuration](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CaptureSelectionBudget](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CaptureRetentionErasurePolicy](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CaptureContract](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CaptureComponentRegistry](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [AcceptedCaptureContract](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CaptureContractLawResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CaptureRunCoordinateV1](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CaptureRunCoordinate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [SourceEffectiveTime](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CaptureEnvelopeV1](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [ProviderInvocationCaptureEvidence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [ProcedureEgressCaptureEvidence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [ProcedureProducerReceiptProtocol](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CaptureProductionRecord](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [VerifiedCaptureMemo](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [ProducerReceiptResolverProtocol](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CaptureProductionUnproven](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [ProviderProducerReceiptResolution](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [ProviderResultToExternalCapture](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CaptureEnvelope](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [InputReceiptSetManifest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [DirectClaimSource](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [DirectByteSpanSelection](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [DirectExternalSelection](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [DirectForeignSourceSelection](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CaptureObjectStoreProtocol](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [LedgerMaterialResolverProtocol](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [DirectCaptureBuildResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CaptureBuildResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CaptureCsvDecoding](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CaptureDecoding](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CaptureDecodingLimits](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [LazyKeyedOverlay](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [ProducerVersions](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [ObservedContent](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CaptureContractV1](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CaptureContractComponents](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CaptureErasureLookupProtocol](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [CaptureDerivation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py), [DeriveReducer](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/captures.py).

**`contracts.cas_contracts`** - [BodyAccessContext](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/cas_contracts.py), [CasObjectMetadata](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/cas_contracts.py), [BodyProjectionProtocol](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/cas_contracts.py).

**`contracts.change_control`** - [StateCoordinate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/change_control.py), [ChangeControlRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/change_control.py).

**`contracts.claim_attestation_store`** - [ClaimAttestationStoreManifest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestation_store.py), [ClaimAttestationEventPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestation_store.py), [ClaimAttestationEvent](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestation_store.py), [ClaimAttestationPartitionGenesis](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestation_store.py), [ClaimAttestationPartitionHead](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestation_store.py), [ClaimAttestationHeadMapEntry](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestation_store.py), [ClaimAttestationHeadMapNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestation_store.py), [ClaimAttestationHeadMapDelta](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestation_store.py), [ClaimAttestationPublishedRoot](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestation_store.py), [ClaimAttestationPublishedPointer](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestation_store.py).

**`contracts.claim_attestations`** - [ClaimAttestationError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestations.py), [ClaimAttestationStatementV1](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestations.py), [ClaimAttestationV1](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestations.py), [VerifiedClaimAttestationV1](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestations.py), [ClaimAttestationStatement](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestations.py), [ClaimAttestation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestations.py), [ClaimAttestationCaptureReference](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestations.py), [PreparedClaimAttestationRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestations.py), [ClaimAttestationResolvedArtifact](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestations.py), [VerifiedClaimAttestation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestations.py), [ClaimAttestationAppendRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestations.py), [ClaimAttestationAppendResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_attestations.py).

**`contracts.claim_reads`** - [ClaimReadBatchRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_reads.py), [ClaimReadBatchResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_reads.py), [ClaimBackingsRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_reads.py), [ClaimBackingsResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_reads.py), [ClaimValuesRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_reads.py), [ClaimValueRecord](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_reads.py), [ClaimValuesResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_reads.py).

**`contracts.claim_type_structure`** - [ClaimTypeStructure](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_type_structure.py), [ClaimTypeStructuralCheck](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_type_structure.py).

**`contracts.claim_types`** - [ClaimTypeFormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_types.py), [ClaimTypeFreshnessHorizonInvalid](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_types.py), [ClaimFreshnessDuration](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_types.py), [ClaimEvidenceFreshness](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_types.py), [ClaimAttestationConsequenceRule](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_types.py), [ClaimAttestationConsequencePolicy](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_types.py), [ClaimTypeMemberDescription](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_types.py), [ClaimType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_types.py), [AcceptedClaimType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_types.py), [ClaimTypeLawResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_types.py), [ClaimInverse](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_types.py), [ClaimInverseObjectKey](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_types.py), [ClaimInverseObjectKeyPart](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_types.py), [ClaimInverseSlotKey](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_types.py), [ClaimTypeContention](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_types.py).

**`contracts.claim_verdicts`** - [ClaimAdjudicationRule](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_verdicts.py), [CaptureVerdictEvidence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_verdicts.py), [EvidenceControlComponent](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_verdicts.py), [EvidenceFreshnessExpiration](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_verdicts.py), [ClaimVerdictResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_verdicts.py), [CaptureReobservationEvidence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_verdicts.py).

**`contracts.claims`** - [ClaimFormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claims.py), [ClaimUnsupportedFormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claims.py), [LiteralClaimObject](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claims.py), [SubjectClaimObject](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claims.py), [ClaimStatement](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claims.py), [ClaimStatementCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claims.py), [ClaimReferentContext](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claims.py), [ClaimCitation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claims.py), [ClaimBacking](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claims.py), [ClaimRetirementAttribution](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claims.py), [ClaimRetireDependent](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claims.py), [ClaimArtifact](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claims.py), [AcceptedClaim](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claims.py), [ClaimLawEvidence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claims.py), [ClaimLawResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claims.py), [CitedSourceWindow](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claims.py), [CaptureEvidenceKindEvaluation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claims.py), [ClaimUnitKey](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claims.py), [NoneClaimObject](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claims.py).

**`contracts.compact_query`** - [QueryFilterEq](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compact_query.py), [QueryFilterNe](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compact_query.py), [QueryFilterLt](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compact_query.py), [QueryFilterLte](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compact_query.py), [QueryFilterGt](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compact_query.py), [QueryFilterGte](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compact_query.py), [QueryFilterIn](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compact_query.py), [QueryFilterExists](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compact_query.py), [QueryFilterContains](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compact_query.py), [QueryFollow](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compact_query.py), [QueryRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compact_query.py), [QueryClaim](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compact_query.py), [QueryClaimValue](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compact_query.py), [QueryColumn](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compact_query.py), [QueryReplay](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compact_query.py), [QueryReceipt](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compact_query.py), [QueryResultRecord](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compact_query.py), [QueryNone](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compact_query.py).

**`contracts.compiler_upgrade`** - [CompilerUpgrade](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compiler_upgrade.py).

**`contracts.cron`** - [CronExpressionError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/cron.py), [CronSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/cron.py).

**`contracts.declared_blocks`** - [PresentationPolicyV1](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py), [ProjectionAdvisoryPolicy](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py), [PresentationPolicy](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py), [ProjectionCoverageBinding](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py), [ProjectionCoverageObservation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py), [ReviewWorkspaceObservation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py), [ProjectionClaimBacking](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py), [ProjectionArtifactBacking](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py), [ProjectionResolvedParameterBinding](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py), [ProjectionQueryBacking](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py), [ProjectionBlockStampV1](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py), [ProjectionBlockStamp](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py), [ProjectionMarkerSummary](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py), [ProjectionMarkerError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py), [ProjectionProcessingPolicy](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py), [ProjectionProcessingLimitExceeded](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py), [ProjectionBootstrapUnstampedError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py), [ParsedProjectionBlock](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py), [ProjectionWindow](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py), [BlockRepinResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py), [DeclaredBlockPageObservation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/declared_blocks.py).

**`contracts.diagnostics`** - [LocalDraftEdit](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/diagnostics.py), [GovernedOperationReference](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/diagnostics.py), [CompilerDiagnostic](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/diagnostics.py).

**`contracts.discovery`** - [DiscoveryBudget](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/discovery.py), [DiscoveryMatchBasis](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/discovery.py), [DiscoveryHit](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/discovery.py), [DiscoveryRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/discovery.py), [DiscoveryPage](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/discovery.py).

**`contracts.documents`** - [DocumentLink](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/documents.py), [DocumentPin](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/documents.py), [DocumentAuthority](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/documents.py), [DocumentLifecycle](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/documents.py), [DocumentShell](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/documents.py), [DocumentArtifactAdapter](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/documents.py), [BodyVerifierProtocol](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/documents.py), [AcceptedDocument](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/documents.py), [DocumentLawResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/documents.py).

**`contracts.errors`** - [CruxibleError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [CanonicalEncodingError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [MerkleIntegrityError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [FormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [SinceRequestInvalid](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ClaimAttestationRequestInvalid](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [InstanceIncompatiblePrereleaseContent](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ReseedRequired](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [InstanceDecommissioned](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [SemanticDeltaLimitError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [BootstrapError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ObjectFormatConflict](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [GitError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [SigningKeyError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [CasError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [JournalError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [JournalConflictError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [JournalIntegrityError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ExecutionError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [DocumentFormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [DocumentNotFoundError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [SubjectFormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [SubjectNotFoundError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ClaimNotFoundError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProposalAdmissionError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProposalWithdrawnError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProposalRejectedError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProposalNotFoundError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProposalSelectorAmbiguousError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProposalContentUnavailable](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProposalReadmitAlreadyAccepted](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProposalReadmitNotStale](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProposalStale](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProposalReadmitRequiresResubmission](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProposalActivationRequestInvalid](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProposalIntegrityError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProposalEvaluationIntegrityError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ApprovalIntegrityError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [PrincipalIntegrityError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [SettlementIntegrityError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [SettlementEvidenceUnproven](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ReplayCheckpointError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ReadRefusalError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [WriteRefusalError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProjectionError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProjectionCoordinateError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProjectionFormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProjectionPublicationError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProjectionIntegrityError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ApprovalRequirementUnmet](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ApprovalSignerAfterBase](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProposalAlreadyAccepted](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProposalReadmitNotAuthor](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py), [ProposalWithdrawNotAuthor](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/errors.py).

**`contracts.floor`** - [FloorEntry](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/floor.py), [FloorManifest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/floor.py), [FloorHead](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/floor.py), [FloorDeltaFile](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/floor.py), [FloorDelta](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/floor.py), [FloorApplyResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/floor.py).

**`contracts.text_display`** - the text `str()` and the CLI print for orient results, coordinates, write outcomes, landings, intents and vocabulary-file results: [render_orient](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/text_display.py), [write_outcome_lines](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/text_display.py), [landing_lines](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/text_display.py), [render_intent](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/text_display.py), [vocabulary_plan_lines](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/text_display.py), [render_vocabulary_export](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/text_display.py), [render_vocabulary_apply](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/text_display.py). A query page prints the table `cruxible query` prints ([render_query_table](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/authoring/compact_query.py)). A `next` page prints through [next_lines](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/text_display.py) and a `get` card through [render_get](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_text.py), the renderers `cruxible next` and `cruxible get` print with.

**`contracts.get_display`** - [GetValueDisplay](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_display.py).

**`contracts.get_reads`** - [ByteRange](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetCoordinate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetContender](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetClaimCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetSubjectClaim](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetSubjectCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetEvidenceRule](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetClaimTypeCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetDocumentCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetProcedureTrackRecord](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetProcedureNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetProcedureCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetQueryParameter](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetQueryCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetCaptureContractCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetTriggerCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetProposalChange](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetProposalRefusal](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetProposalCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetPrincipalCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetApprovalPolicyCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetProcedureRuntimePolicyCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetProviderCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetCaptureEvidence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetAttestationEvidence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetEvidence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetRevision](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetHistory](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetBody](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetBatchRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetBatchResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [Backlink](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetBacklinks](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetCapabilityCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetContractCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetNoteCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetContractField](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetSubjectKindCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetChangeSetReason](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetProposedReason](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetDocumentLink](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetFieldChanged](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetFieldRebound](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetFieldReobserved](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetFieldRetired](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetFieldStated](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetGuidance](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetIncoming](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetEndPairs](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetKindEnd](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetPairEnd](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetPairs](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetIncomingClaim](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetLineRuns](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetPendingProposal](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetNone](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py), [GetSubjectHistory](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/get_reads.py).

**`contracts.governance`** - [ApprovalRequirement](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/governance.py), [AcceptanceLawCoordinate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/governance.py).

**`contracts.kits`** - [KitArtifact](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [KitProviderFile](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [KitProvider](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [KitProviderFileBytes](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [KitProvenance](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [KitManifest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [KitArtifactBytes](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [KitBundle](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [KitInstalledArtifact](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [KitKeptDivergence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [KitReceipt](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [KitBuildProvider](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [KitBuildRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [KitBuildResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [KitAddRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [KitRemoveRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [KitPathPlan](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [KitProviderStep](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [KitChangeResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [KitProviderStatus](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [InstalledKit](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py), [KitStatus](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kits.py).

**`contracts.laws`** - [InstalledAcceptanceLaw](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/laws.py), [AcceptanceLawRegistry](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/laws.py).

**`contracts.ledger_mirror`** - [LedgerMirrorUrlInvalid](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/ledger_mirror.py), [LedgerMirrorUnset](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/ledger_mirror.py).

**`contracts.line_dispatch`** - [LineEvaluateRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_dispatch.py), [LineTriggerVersion](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_dispatch.py), [LineTriggerOccurrence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_dispatch.py), [LineEvaluateResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_dispatch.py), [LineDispatchRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_dispatch.py), [LineEnablementPrincipal](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_dispatch.py), [LineEnablement](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_dispatch.py), [LineDispatchItem](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_dispatch.py), [LineDispatchResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_dispatch.py).

**`contracts.line_inbox`** - [InboxLinkProposal](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_inbox.py), [InboxLinkSubject](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_inbox.py), [InboxAcknowledged](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_inbox.py), [InboxDismissed](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_inbox.py), [InboxLinked](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_inbox.py), [InboxSighting](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_inbox.py), [InboxItemEnvelope](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_inbox.py), [InboxListEntry](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_inbox.py), [InboxList](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_inbox.py), [InboxItem](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_inbox.py), [InboxDismissRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_inbox.py), [InboxLinkRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_inbox.py), [InboxDispositionResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_inbox.py), [InboxRow](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_inbox.py), [InboxRows](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/line_inbox.py).

**`contracts.merkle`** - [MerkleDomainFamily](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/merkle.py), [MerkleNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/merkle.py), [MerkleTree](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/merkle.py).

**`contracts.operational_reads`** - [LiveHead](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [LiveView](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [RunRow](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [GetLineEnablement](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [GetLineOccurrence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [GetLineTrigger](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [GetLineCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [GetCaptureErasure](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [GetCaptureCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [GetPredictionWindow](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [GetResolutionContractCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [GetMandateCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [GetRunNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [GetRunCurrentNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [GetRunTrigger](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [GetPendingInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [GetRunOutcome](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [GetProcedureRunCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [OrientLine](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [OrientCapture](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [OrientCaptureContract](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [OrientPrediction](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [OrientMandate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [GetCaptureDerivation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [GetCaptureReducer](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [GetRunListMember](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [GetRunbookCard](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [GetRunbookStep](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [MandateConditionView](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [MandateScope](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [OrientRunbook](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [OrientSource](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [OrientSourceContract](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py), [OrientSourceLanding](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/operational_reads.py).

**`contracts.orient`** - [OrientYou](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientPredicate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientKind](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientKindDetail](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientClaimCounts](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientArtifactCounts](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientQuery](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientDocument](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientProcedure](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientEnablements](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientAttention](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientFloor](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [Head](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientActivityCaptureErased](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientActivityCaptureLanded](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientActivityGenerationAccepted](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientActivityInboxDisposed](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientActivityInboxPosted](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientActivityLineStateChanged](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientActivityOccurrenceDue](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientActivityOccurrenceLapsed](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientActivityRecordUnavailable](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientActivityRunFinished](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientActivityRunStarted](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientGeneration](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientGraph](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientGraphEdge](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientGraphNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientGraphTotals](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientPin](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientOperation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientKindSummary](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientCapability](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientContract](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientKindEnd](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientSubjectKind](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py), [OrientVocabularyFile](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/orient.py).

**`contracts.persistent`** - [PersistentMap](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/persistent.py), [MapMutation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/persistent.py).

**`contracts.policies`** - [CorroborationRequirement](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policies.py), [FreezeRequirement](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policies.py), [ClaimAdmissionPolicy](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policies.py), [ClaimResolutionPolicy](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policies.py), [ClaimEvidenceAdmissionRule](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policies.py), [ClaimEvidenceAdmissionPolicy](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policies.py), [ClaimCorroborationResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policies.py), [ClaimAdmissionEvaluationAccount](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policies.py), [ClaimAdmissionCandidateContext](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policies.py), [ClaimAdmissionCandidateResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policies.py), [EvidenceAdmissionInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policies.py), [ClaimEvidenceAdmissionResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policies.py), [ClaimEvidenceAdmissionTrace](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policies.py), [ResolutionContender](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policies.py), [ClaimResolutionResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policies.py), [CaptureContractAdmission](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policies.py).

**`contracts.policy_rows`** - [PolicyInForce](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/policy_rows.py).

**`contracts.predictions`** - [ResolutionContractInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/predictions.py), [PredictRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/predictions.py), [PredictResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/predictions.py), [ObservationSettlementEvidence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/predictions.py), [TerminalSettlementEvidence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/predictions.py), [SettleRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/predictions.py), [SettleResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/predictions.py).

**`contracts.principals`** - [AuthoringRefusal](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/principals.py), [PrincipalRegistrySnapshot](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/principals.py).

**`contracts.procedure_mandates`** - [ProcedureMandateError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedure_mandates.py), [AcceptedProcedureMandate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedure_mandates.py), [ProcedureMandateLawResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedure_mandates.py), [ScopedClaimType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedure_mandates.py), [ProcedureMandateInvocation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedure_mandates.py), [ProcedureMandateEvaluation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedure_mandates.py), [MandateClaimScope](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedure_mandates.py), [MandateCondition](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedure_mandates.py), [ProcedureMandate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedure_mandates.py), [ProcedureMandateAny](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedure_mandates.py).

**`contracts.procedure_runtime_policy`** - [ProcedureRuntimePolicyFormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedure_runtime_policy.py), [ProcedureRuntimePolicy](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedure_runtime_policy.py).

**`contracts.procedures.artifacts`** - [ProcedureFormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/artifacts.py), [ProcedureArtifact](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/artifacts.py), [ProcedureNodeSupport](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/artifacts.py), [AcceptedProcedure](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/artifacts.py), [ProcedureLawResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/artifacts.py).

**`contracts.procedures.contracts`** - [ProcedureContractValidationError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/contracts.py), [ProcedureContractItemBudgetExceeded](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/contracts.py), [ProcedureContractListObservation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/contracts.py), [ValidatedProcedureContract](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/contracts.py), [AcceptedProcedureContractValidator](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/contracts.py).

**`contracts.procedures.graph`** - [ProcedureGraphFormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/graph.py), [ProcedureGraph](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/graph.py), [ProcedureNodeDigests](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/graph.py).

**`contracts.procedures.line_specs`** - [LineSpecFormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/line_specs.py), [LineSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/line_specs.py), [AcceptedLineSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/line_specs.py), [LineSpecLawResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/line_specs.py), [EphemeralLineSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/line_specs.py), [LineBudgets](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/line_specs.py), [LineBudgetsInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/line_specs.py), [BindingSide](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/line_specs.py), [SlotBindingVerdict](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/line_specs.py), [SlotNeed](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/line_specs.py), [SlotCapabilityUnresolved](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/line_specs.py).

**`contracts.procedures.measurements`** - [ProcedureMeasurementExpectation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/measurements.py), [AcceptedQueryProcedureMeasurement](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/measurements.py), [ClaimAttestationProcedureMeasurement](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/measurements.py), [ClaimStatementProcedureMeasurement](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/measurements.py), [ProcedureMeasurementSituationShape](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/measurements.py), [ProcedureMeasurementReviewTrigger](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/measurements.py), [ProcedureMeasurementDeclaration](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/measurements.py).

**`contracts.procedures.pin_expectations`** - [PinExpectation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/pin_expectations.py).

**`contracts.procedures.readings`** - [ProcedureMeasurementEligibility](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/readings.py), [ProcedureMeasurementResolutionSummary](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/readings.py), [ProcedureReadingSummary](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/readings.py), [ProcedureMeasurementRow](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/readings.py), [ProcedureMeasureRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/readings.py), [ProcedureMeasureResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/readings.py), [ProcedureMeasurementContractStatus](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/readings.py), [ProcedureReadingsRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/readings.py), [ProcedureReadingsResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/readings.py).

**`contracts.procedures.results`** - [ProcedureJournalCoordinate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureBudgetRefusalDetail](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureAdmissionRefusal](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureNodeRefusal](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureOperationalFailure](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureInternalFailure](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureRunAttribution](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureRunAttributionWithheld](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureRunReceiptWithheld](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureChildInvocation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureBudgetExceededDetail](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureBudgetExhausted](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureHaltTerminal](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureBudgetBoundaryObservation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureRunBudgetObserved](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureRunNodePinSet](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureReplayInputProjection](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureProviderBinding](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureSelectionDecision](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureAdmissionMaterialMember](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureAdmissionMaterialManifest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureAcquisitionPlan](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureSourceObservation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureSourceCaptureAssociation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureTerminalEgressChild](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [InboxPostTruncation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureTerminalEgress](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureRunBudgetDeclared](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureRunBudget](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureRunReceipt](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [ProcedureFailureCause](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py), [LineOpenProposalOutcome](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/results.py).

**`contracts.procedures.windows`** - [CaptureEventSelector](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/windows.py), [TriggerEventReference](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/windows.py), [FixedWindow](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/windows.py), [CaptureEventWindow](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/windows.py), [BoundObservationWindow](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/windows.py), [LineTriggerBinding](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/windows.py).

**`contracts.projection`** - [AcceptedProjectionCoordinate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/projection.py), [AcceptedCoordinate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/projection.py), [CandidateGenerationProjectionCoordinate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/projection.py).

**`contracts.projection_extensions`** - [ProjectionFactDeclaration](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/projection_extensions.py), [ProjectionFact](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/projection_extensions.py), [ProjectionExtensionRegistry](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/projection_extensions.py).

**`contracts.proposal_models`** - [AuthenticatedActor](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/proposal_models.py), [ProposalReceiveLimits](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/proposal_models.py), [ProposalAdmissionRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/proposal_models.py), [ProposalWithdrawalRecord](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/proposal_models.py), [ProposalSettleSubmission](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/proposal_models.py), [ProposalReadmissionLink](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/proposal_models.py), [ProposalAdmissionRecord](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/proposal_models.py), [ProposalEvaluationRecord](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/proposal_models.py), [ProposalResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/proposal_models.py), [ProposalPreviewEvaluation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/proposal_models.py), [ProposalPreview](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/proposal_models.py), [ProposalTransportProtocol](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/proposal_models.py), [ProposalItemReason](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/proposal_models.py), [ProposalItemReasonLink](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/proposal_models.py).

**`contracts.provider_execution`** - [ProviderSecretReference](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_execution.py), [ProviderSecretBindingIdentity](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_execution.py), [ProviderSecretReceiptReference](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_execution.py), [ProviderSecretResolutionPlan](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_execution.py), [ProviderBudgetTranslation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_execution.py), [ProviderEgressObservation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_execution.py), [VerifiedProviderBinding](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_execution.py), [ProviderExternalOccurrencePlan](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_execution.py), [ProviderInvocationOutcome](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_execution.py), [ProviderInvocationReceipt](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_execution.py), [ProviderInvocationOutputDigest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_execution.py), [ProcedureDerivedSourceRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_execution.py), [ProviderInvocationStarted](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_execution.py), [ProviderInvocationCompleted](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_execution.py).

**`contracts.provider_installation`** - [ProviderWheelObject](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_installation.py), [ProviderInstallRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_installation.py), [ProviderOperationReadiness](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_installation.py), [ProviderInstallResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_installation.py), [ProviderPackageSummary](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_installation.py), [InstalledProvider](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_installation.py), [ProviderCatalog](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_installation.py).

**`contracts.providers`** - [ProviderFormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [ProviderSigningKey](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [ProviderV1](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [ProviderDistributionRef](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [ProviderImplementationManifest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [ProviderRuntimeManifest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [ProviderDistributionPin](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [ProviderLocalDistributionPin](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [ProviderImageProvenance](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [ProviderContainerBackendPin](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [ProviderLocalEnvBackendPin](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [ProviderRuntimeArtifactPayloadV1](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [ProviderRuntimeArtifactPayload](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [ProviderLocalMaterializationReference](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [ProviderContainerMaterializationReference](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [ProviderImplementationRecord](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [ProviderV2](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [Provider](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [AcceptedProvider](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [ProviderLawResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [ProviderBuild](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py), [ProviderBuildName](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/providers.py).

**`contracts.query.definitions`** - [QueryDefinitionFormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/definitions.py), [QueryEvaluationPolicy](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/definitions.py), [QueryDefinition](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/definitions.py), [QueryDefinitionSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/definitions.py), [AcceptedQueryDefinition](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/definitions.py), [QueryDefinitionLawResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/definitions.py).

**`contracts.query.grammar`** - [QueryReferenceInventory](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryLiteralRef](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryParameterRef](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryClaimValueRef](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QuerySubjectFieldRef](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryEvaluationTimeRef](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryComparisonFilter](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryMembershipFilter](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryClaimPresenceFilter](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryConjunctionFilter](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryDisjunctionFilter](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryNegationFilter](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryParameterDeclaration](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryEntry](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryArtifactsEntry](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryTraversalStep](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryOrdering](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryProjectionField](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryProjection](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryInclude](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryBudgets](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryClaimFieldRef](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryDiscriminatorMissingError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryPairPart](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py), [QueryPairStep](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/grammar.py).

**`contracts.query.parameters`** - [QueryParameters](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/parameters.py).

**`contracts.query.results`** - [QueryArtifactDefinition](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/results.py), [QueryClaimVisibility](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/results.py), [QueryConflict](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/results.py), [QueryRefusal](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/results.py), [QueryRowBinding](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/results.py), [QueryProjectedField](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/results.py), [QueryProjectedFields](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/results.py), [QueryIncludeItem](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/results.py), [QueryIncludeResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/results.py), [QueryResultRow](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/results.py), [QueryTruncation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/results.py), [QueryVerdictExclusion](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/results.py), [QueryVerdictVisibility](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/results.py), [QueryParameterBinding](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/results.py), [ClaimQueryResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/results.py), [QueryExecutionReceipt](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/results.py).

**`contracts.query.values`** - [QueryTypedValue](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/values.py).

**`contracts.read_values`** - [WholeValueRead](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/read_values.py), [TruncatedText](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/read_values.py), [ShownObject](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/read_values.py), [ClaimLine](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/read_values.py).

**`contracts.records`** - [Record](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/records.py), [RecordConstructor](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/records.py).

**`contracts.repairs`** - [RepairOperation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/repairs.py), [HandEditInstruction](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/repairs.py), [HandEditRepair](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/repairs.py), [ServedRepairEnvelope](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/repairs.py).

**`contracts.resolution_contracts`** - [ClaimVersionReference](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/resolution_contracts.py), [ResolutionContract](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/resolution_contracts.py), [ResolutionContractReference](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/resolution_contracts.py), [InvestigationBinding](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/resolution_contracts.py), [ResolutionContractsRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/resolution_contracts.py), [ResolutionContractView](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/resolution_contracts.py), [ResolutionContractsResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/resolution_contracts.py).

**`contracts.resolution_rules`** - [PredictionEqualityRule](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/resolution_rules.py), [PredictionThresholdRule](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/resolution_rules.py), [PredictionPresenceRule](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/resolution_rules.py), [PredictionObservationSelector](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/resolution_rules.py).

**`contracts.runtime_credentials`** - [RuntimeCredentialMintStatement](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runtime_credentials.py), [RuntimeCredentialPrincipalProof](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runtime_credentials.py).

**`contracts.semantic`** - [SemanticSelector](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/semantic.py), [SemanticAddress](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/semantic.py), [ContentSpan](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/semantic.py), [SourceMapping](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/semantic.py).

**`contracts.file_catalog`** - [FileCatalogEntry](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/file_catalog.py), [ProcedureProjectionCatalogEntry](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/file_catalog.py), [FileCatalog](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/file_catalog.py), [ResolvedFileInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/file_catalog.py), [CompiledFileDocument](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/file_catalog.py), [FileCompilationManifest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/file_catalog.py), [FileCompilationBundle](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/file_catalog.py), [FileAlignment](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/file_catalog.py), [FileCatalogRenameRequired](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/file_catalog.py).

**`contracts.source_references`** - [ProvisionalSemanticReadCoordinate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/source_references.py), [CandidateGenerationReadCoordinate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/source_references.py), [LedgerSourceReference](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/source_references.py), [CasSourceReference](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/source_references.py), [ExternalSourceReference](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/source_references.py), [SourceSchemaRegistry](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/source_references.py), [EvidenceCommitment](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/source_references.py), [CoverageDescriptor](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/source_references.py), [SourceHandle](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/source_references.py), [BodyAccessResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/source_references.py), [SourceDereferenceResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/source_references.py), [OpenSourceRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/source_references.py).

**`contracts.subjects`** - [SubjectShell](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/subjects.py), [AcceptedSubject](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/subjects.py), [SubjectLawResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/subjects.py), [SubjectAssignment](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/subjects.py).

**`contracts.triggers`** - [TriggerFormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/triggers.py), [CadenceSchedule](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/triggers.py), [CronSchedule](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/triggers.py), [CaptureLandingSchedule](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/triggers.py), [WindowCloseSchedule](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/triggers.py), [GenerationAcceptedSchedule](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/triggers.py), [NoTriggerInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/triggers.py), [CaptureEventInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/triggers.py), [InternalActionSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/triggers.py), [LineTarget](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/triggers.py), [ActionTarget](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/triggers.py), [Trigger](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/triggers.py), [AcceptedTrigger](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/triggers.py), [TriggerLawResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/triggers.py), [RunbookTarget](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/triggers.py).

**`contracts.types`** - [StrictModel](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/types.py), [PrincipalRecord](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/types.py), [TrustRoot](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/types.py), [StorageLayout](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/types.py), [CompilerCoordinate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/types.py), [GenesisCoordinate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/types.py), [GenerationDescriptor](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/types.py), [AuthorityMatrix](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/types.py), [Decommission](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/types.py), [Descriptor](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/types.py), [PrincipalInspection](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/types.py), [Inspection](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/types.py).

**`contracts.workspace_advertisement`** - [WorkspaceAdvertisement](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/workspace_advertisement.py).

**`contracts.workspace_file`** - [WorkspaceFileSourceRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/workspace_file.py), [SourceReadReceipt](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/workspace_file.py), [ExecutedWorkspaceFileSourceRequestV2](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/workspace_file.py), [WorkspaceReadProblem](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/workspace_file.py), [WorkspaceBindingDigestAuthored](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/workspace_file.py), [WorkspaceFileGlobRequestV1](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/workspace_file.py), [WorkspaceFileRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/workspace_file.py), [WorkspaceFileSourceRequestV2](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/workspace_file.py), [WorkspaceFilesRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/workspace_file.py), [WorkspaceReadShape](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/workspace_file.py), [WorkspaceReadShapeRefused](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/workspace_file.py).

**`contracts.workspace_layout`** - [WorkspaceError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/workspace_layout.py), [WorkspaceDirectoryConflict](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/workspace_layout.py).

**`contracts.write`** - [SelfEvidence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [CaptureEvidence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [ContractEvidence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [FileEvidence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [SlotRef](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [SetChange](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [AddChange](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [RetireChange](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [SetRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [RetireRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [WriteRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [ChangeOutcome](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [WriteProposalRef](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [ApprovalNeeded](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [VerdictNotSupportedWarning](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [NewerCaptureNotCitableWarning](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [CitationsRetainedWarning](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [WriteRefusal](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [WriteOutcome](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [DocConfirmationOutcome](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [AboutChange](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [AppendSection](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [DocEditObservation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [DocOutcome](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [ReplaceSection](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [SectionEvidence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [CataloguedFile](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [CreateChange](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [CreateKeyPart](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [CreatedSubject](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [NoneValue](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py), [RebindChange](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/write.py).

**`contracts.actions`** - [ActionRunRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/actions.py), [ActionRunOutcome](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/actions.py), [ActionRunResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/actions.py).

**`contracts.attestation_evidence`** - [ClaimAttestationEvidenceRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/attestation_evidence.py), [ClaimAttestationEvidenceResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/attestation_evidence.py).

**`contracts.authoring_landing`** - [AuthoringLanded](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring_landing.py), [AuthoringProposed](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring_landing.py), [AuthoringRefused](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/authoring_landing.py).

**`contracts.backlinks`** - [BacklinksRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/backlinks.py), [BacklinksResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/backlinks.py).

**`contracts.canonical_forms`** - [CanonicalFormDidNotConverge](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/canonical_forms.py).

**`contracts.capabilities`** - [CapabilityFormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capabilities.py), [CapabilityRef](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capabilities.py), [Capability](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capabilities.py), [CapabilitySlot](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capabilities.py).

**`contracts.capability_fit`** - [Fits](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capability_fit.py), [Unfit](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capability_fit.py), [EffectUnequal](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capability_fit.py), [TruncationUnfit](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capability_fit.py), [FitUnresolved](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capability_fit.py).

**`contracts.capture_contract_inputs`** - [CaptureContractInputRecord](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capture_contract_inputs.py).

**`contracts.capture_layouts`** - [LayoutRecordSet](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capture_layouts.py), [CaptureLayout](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capture_layouts.py), [DeclaredCaptureKind](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capture_layouts.py), [LayoutGap](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/capture_layouts.py).

**`contracts.claim_evidence`** - [ExtractedBasis](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_evidence.py), [CaptureBasis](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_evidence.py), [DerivedBasis](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_evidence.py), [MeasuredBasis](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_evidence.py), [CompleteWhenResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_evidence.py), [AbsenceWitness](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_evidence.py), [ClaimEvidenceReceipt](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_evidence.py), [ClaimsDiagnostic](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_evidence.py), [CompletenessReason](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_evidence.py), [RunCompleteness](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_evidence.py).

**`contracts.claim_type_inputs`** - [ClaimTypeInputValidationError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_type_inputs.py), [ClaimEvidenceFreshnessInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_type_inputs.py), [ClaimTypeMemberDescriptionInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_type_inputs.py), [ClaimInverseInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_type_inputs.py), [ClaimTypeInputRecord](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_type_inputs.py), [ClaimTypeInputIncomplete](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_type_inputs.py), [ClaimTypeEvidenceRulesRequired](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_type_inputs.py), [ClaimTypeInputReferenceError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_type_inputs.py), [ClaimTypeMemberDescriptionsStale](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_type_inputs.py), [ClaimTypeDefaultRoleNotPermitted](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_type_inputs.py), [ClaimTypeSourcesRetired](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_type_inputs.py), [ClaimTypeFamilyRuleNotAuthored](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_type_inputs.py), [ClaimTypePerFileEvidenceRule](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/claim_type_inputs.py).

**`contracts.compiler_upgrade_landing`** - [CompilerUpgradeLanded](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compiler_upgrade_landing.py), [CompilerUpgradeProposed](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compiler_upgrade_landing.py), [CompilerUpgradeSigningKey](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compiler_upgrade_landing.py), [CompilerUpgradeResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/compiler_upgrade_landing.py).

**`contracts.content_memo`** - [FrozenDict](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/content_memo.py), [FrozenList](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/content_memo.py), [ParseMemo](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/content_memo.py), [ValueMemo](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/content_memo.py).

**`contracts.doc_sections`** - [DocSectionError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/doc_sections.py), [DocSection](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/doc_sections.py), [SectionDocument](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/doc_sections.py), [SectionEdit](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/doc_sections.py).

**`contracts.duplicates`** - [DuplicatesAuditRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/duplicates.py), [DuplicateSubject](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/duplicates.py), [DuplicateSubjectGroup](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/duplicates.py), [DuplicateKeyGroup](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/duplicates.py), [DuplicateValue](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/duplicates.py), [DuplicateValueGroup](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/duplicates.py), [DuplicatesAuditScanned](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/duplicates.py), [DuplicatesAuditResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/duplicates.py).

**`contracts.floor_inventory`** - [FloorInventory](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/floor_inventory.py), [FloorManifestState](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/floor_inventory.py).

**`contracts.identity_normalizers`** - [KeyNormalizationRefused](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/identity_normalizers.py), [NoneNormalizer](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/identity_normalizers.py), [LowercaseNormalizer](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/identity_normalizers.py), [Pep503Normalizer](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/identity_normalizers.py), [PurlTypeNormalizer](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/identity_normalizers.py), [PurlTypeRule](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/identity_normalizers.py), [PurlIdentity](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/identity_normalizers.py).

**`contracts.kit_requires`** - [KitRequirement](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/kit_requires.py).

**`contracts.law_problems`** - [LawProblem](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/law_problems.py).

**`contracts.mandate_scope`** - [MandateChangeScope](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/mandate_scope.py), [MandateChanges](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/mandate_scope.py), [MandateValueCondition](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/mandate_scope.py), [SettleScopeGap](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/mandate_scope.py).

**`contracts.notes`** - [NoteFormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/notes.py), [Note](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/notes.py), [AcceptedNote](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/notes.py), [NoteLawResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/notes.py).

**`contracts.procedures.acquisition_rules`** - [LineAcquisitionRule](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/acquisition_rules.py), [AcquisitionRule](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/acquisition_rules.py), [AcquisitionInputDecision](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/acquisition_rules.py).

**`contracts.procedures.authored`** - [ReadStep](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [CallStep](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [ProjectStep](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [ShapeFieldSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [ShapeSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [FilterSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [JoinSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [AggregateSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [DedupeSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [UnionSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [DeriveCaseSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [DeriveSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [TransformStep](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [AbortDetail](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [AbortAction](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [HaltAction](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [GotoAction](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [GuardStep](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [InboxStep](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [ClaimsSubjectSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [ClaimTemplateSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [ClaimsExpectBySpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [ClaimsStep](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [EmitStep](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [InvokeStep](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [SelectStep](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [RepeatCall](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [RepeatTransform](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [RepeatStep](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [HaltStep](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [ProcedureLimits](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [ReturnFrom](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [ReturnFields](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [ProcedureSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py), [ProcedureSpecError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored.py).

**`contracts.procedures.authored_base`** - [StepOptions](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/authored_base.py).

**`contracts.procedures.capture_outputs`** - [CaptureOutputDescriptor](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/capture_outputs.py), [TriggerTargetRefused](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/capture_outputs.py).

**`contracts.procedures.claims`** - [ClaimsSubject](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/claims.py), [ClaimsExpectByEnd](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/claims.py), [ClaimTemplate](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/claims.py), [ClaimsNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/claims.py).

**`contracts.procedures.decompile`** - [ProcedureNotDecompilable](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/decompile.py).

**`contracts.procedures.dispositions`** - [ProcedureResolutionDispositionRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/dispositions.py), [ResolutionDispositionSummary](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/dispositions.py), [ProcedureResolutionDispositionResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/dispositions.py), [ProcedureMeasurementReview](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/dispositions.py).

**`contracts.procedures.extract`** - [ExtractField](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/extract.py), [CompleteWhen](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/extract.py), [ExtractNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/extract.py).

**`contracts.procedures.layout_extract`** - [LayoutExtractRefused](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/layout_extract.py), [KeyTypeOverride](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/layout_extract.py), [LayoutExtractNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/layout_extract.py), [LayoutExtractStep](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/layout_extract.py).

**`contracts.procedures.models`** - [ProcedureBudget](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/models.py), [ProcedureHardCaps](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/models.py), [ProcedureDefinition](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/models.py).

**`contracts.procedures.node_summary`** - [ExtractCompleteWhen](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/node_summary.py), [ExtractRunSummary](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/node_summary.py), [TransformRunSummary](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/node_summary.py), [ReadRunSummary](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/node_summary.py), [CallRunSummary](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/node_summary.py), [GuardOperand](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/node_summary.py), [GuardRunSummary](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/node_summary.py), [ClaimsRunSummary](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/node_summary.py), [EgressRunSummary](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/node_summary.py), [HaltRunSummary](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/node_summary.py), [RepeatRunSummary](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/node_summary.py), [RunRefusalCount](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/node_summary.py), [RunCounts](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/node_summary.py).

**`contracts.procedures.nodes`** - [ReadNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [CallNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [ShapeField](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [TransformShapeSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [TransformFilterSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [TransformJoinSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [TransformAggregateSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [TransformDedupeSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [TransformUnionSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [DeriveCase](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [TransformDeriveSpec](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [TransformNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [GuardNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [ProjectNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [RepeatBodyNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [RepeatNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [CaptureEgressNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [InboxEgressNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [HaltNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [RetiredNodeKind](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [SelectNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py), [InvokeNode](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/nodes.py).

**`contracts.procedures.reads`** - [ProcedureReadCeiling](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/procedures/reads.py).

**`contracts.proposal_summary`** - [ReviewSummaryValue](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/proposal_summary.py), [ReviewSummaryCounts](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/proposal_summary.py), [ReviewSummaryRow](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/proposal_summary.py), [ReviewSummaryGroup](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/proposal_summary.py), [ReviewGuidance](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/proposal_summary.py), [ProposalReviewSummary](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/proposal_summary.py).

**`contracts.provider_operations`** - [OperationRefusal](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_operations.py), [OperationSignature](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_operations.py), [LineBinding](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_operations.py), [OperationValueRefused](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_operations.py), [OperationItemBudgetExceeded](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_operations.py).

**`contracts.provider_registration`** - [RegistrationResource](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_registration.py), [RegistrationRuntimeRequirement](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_registration.py), [OperationSource](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_registration.py), [DeclaredOperation](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_registration.py), [BuiltAgainstCapability](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_registration.py), [BuiltAgainstCaptureKind](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_registration.py), [ProviderDeclares](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_registration.py), [PackageRegistration](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/provider_registration.py).

**`contracts.public_names`** - [NamePair](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/public_names.py), [PublicNameMap](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/public_names.py).

**`contracts.query.authored`** - [QueryMaximumInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/authored.py), [QueryOrderInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/authored.py), [QuerySpecInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/authored.py), [QuerySpecError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/authored.py), [FilterOperand](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/authored.py), [FilterExpression](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/authored.py), [QuerySpecResolver](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/query/authored.py).

**`contracts.recompilation`** - [RecompiledMemberChange](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/recompilation.py), [ProposalRecompiled](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/recompilation.py).

**`contracts.refs`** - [Ref](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/refs.py).

**`contracts.refusal_receipts`** - [RefusedClaim](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/refusal_receipts.py), [PriorRefusalReceipt](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/refusal_receipts.py), [PriorRefusalCoverage](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/refusal_receipts.py).

**`contracts.runbooks`** - [RunbookFormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runbooks.py), [Runbook](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runbooks.py), [AcceptedRunbook](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runbooks.py), [RunbookLineState](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runbooks.py), [RunbookLawResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runbooks.py), [RunbookStepOutcome](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runbooks.py), [RunbookRunResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runbooks.py), [RunbookRunRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runbooks.py), [RunbookPreviewRead](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runbooks.py), [RunbookPreviewWrite](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runbooks.py), [RunbookPreviewCall](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runbooks.py), [RunbookPreviewInputLimits](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runbooks.py), [RunbookPreviewInput](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runbooks.py), [RunbookSettleChange](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runbooks.py), [RunbookSettleScope](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runbooks.py), [RunbookPreviewAuthority](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runbooks.py), [RunbookPreviewCascade](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runbooks.py), [RunbookPreviewStep](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runbooks.py), [RunbookOrderProblem](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runbooks.py), [RunbookPreview](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/runbooks.py).

**`contracts.shapes`** - [ContractFormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [ContractTypeRefused](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [ContractRef](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [StringType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [IntType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [DecimalType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [NumberType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [BoolType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [DateType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [DateTimeType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [DurationType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [EnumType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [EnumOfType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [ListType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [NestedType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [VariantType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [KeyType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [KeyPartType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [SubjectType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [CaptureType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [FieldResultType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [RecordType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [ResultType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [RefusalType](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [ContractField](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [Contract](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [ContractLawProblem](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [Problem](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [FieldPresent](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [FieldAbsent](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [FieldInvalid](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [RecordValue](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [RecordArm](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [InvalidRecordArm](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [DuplicateArm](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [KeyValueRefused](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [KeyPartOutOfBounds](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [KeyCanonicalizer](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [LiteralOperand](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [CountOperand](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [Comparison](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [Membership](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [Presence](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [AllOf](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [AnyOf](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py), [Not](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/shapes.py).

**`contracts.subject_kinds`** - [SubjectKindFormatError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/subject_kinds.py), [SubjectEnd](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/subject_kinds.py), [SubjectKeyRule](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/subject_kinds.py), [SubjectKindKeys](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/subject_kinds.py), [SubjectKindMinted](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/subject_kinds.py), [SubjectKind](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/subject_kinds.py), [AcceptedSubjectKind](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/subject_kinds.py), [SubjectKindLawResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/subject_kinds.py), [KeyClaimTypeShape](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/subject_kinds.py), [SubjectIdUnassignable](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/subject_kinds.py), [SubjectKeyPart](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/subject_kinds.py), [SubjectKeyReference](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/subject_kinds.py).

**`contracts.uploads`** - [CaptureUploadOpenRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/uploads.py), [CaptureUploadSession](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/uploads.py), [CaptureUploadCompleteRequest](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/uploads.py), [CaptureUploadCompleteResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/uploads.py).

**`contracts.vocabulary_file`** - [VocabularyFileError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/vocabulary_file.py), [VocabularyBaselineError](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/vocabulary_file.py), [VocabularyExportRefused](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/vocabulary_file.py), [VocabularyBaseline](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/vocabulary_file.py), [VocabularyMemberMapping](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/vocabulary_file.py), [VocabularyField](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/vocabulary_file.py), [VocabularyKind](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/vocabulary_file.py), [VocabularyFile](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/vocabulary_file.py), [VocabularyExportResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/vocabulary_file.py), [VocabularyPlanEntry](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/vocabulary_file.py), [VocabularyClaimChange](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/vocabulary_file.py), [VocabularyPreflight](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/vocabulary_file.py), [VocabularyPlan](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/vocabulary_file.py), [VocabularyApplyResult](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/vocabulary_file.py).

**`contracts.workspace_root`** - [WorkspaceRoot](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/workspace_root.py), [WorkspaceBoundaryRefused](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/src/cruxible_client/contracts/workspace_root.py).

## Examples

These are usage examples, not additional API definitions. Instance-dependent
examples require the named accepted ontology, definitions, and caller authority.

### Notes and section evidence in a blank workspace

After defining the `shop.part` vocabulary above, `cx.section(...)` and
`tx.note(...)` can initialize a missing or empty Markdown file with its parent
heading scaffold in one atomic write:

```python
basis = cx.section(
    "notes.md",
    heading="Stock check",
    under="Notes",
    body="Confirmed bp-3300 on the shelf.",
)
with cx.tx(because="Record bp-3300 with section evidence and a note.") as tx:
    part = tx.put_raw("shop.part", "bp-3300", status="in_stock", cite=basis)
    tx.note(
        "notes.md",
        heading="Handling note",
        under="Notes",
        text="Keep bp-3300 in dry storage.",
        about=[part],
    )
written = tx.receipt.outcome
```

Once `notes.md` is populated, any misspelled `under=` heading (such as
`under="Notess"`) refuses with `cruxible.doc.section_not_found` and lists the
headings present in the file.

### Connect, snapshot, and review

Configure `CRUXIBLE_SERVER_BEARER_TOKEN` with the credential supplied by your
instance operator. Keep it out of source files and command output. The SDK uses
that credential for the explicit instance; it does not create a principal or
obtain approval authority by connecting.

```python
from pathlib import Path
from cruxible_client import Cruxible

with Cruxible.connect(
    target="http://localhost:8000",  # Or unix:/path/to/daemon.sock
    instance="your-instance-id",
    workspace=Path.cwd(),
) as cx:
    print(cx.orient().coordinate)
```

Accepted reads on `cx` use the current head by default. Each request resolves
one coordinate on the daemon; pagination retains that coordinate. `cx.coordinate`
reports the last observed coordinate without performing I/O. Typed references
carry explicit coordinates and remain pinned. Mixed-coordinate Claim batches
refuse rather than silently moving a reference.

Use `snapshot = cx.at(coordinate)` (or `Cruxible.connect(..., at=coordinate)`)
for a fixed context. `snapshot.get(...)`, `snapshot.list(...)`, and `snapshot.sql(...)` stay at that coordinate.
`refresh()` on a pinned context refreshes that same snapshot.
Borrowed contexts share the original connection's lifetime; closing one does not
close the original transport.

`cx.activate(proposal_id)` requests acceptance and returns its exact coordinate;
it writes nothing locally and approves nothing. For exact readback,
even if another writer has advanced the head again:

```python
receipt = cx.activate(proposal_id)
if receipt.accepted_coordinate is not None:
    accepted = cx.at(receipt.accepted_coordinate)
    claims = [accepted.get(claim_id).value for claim_id in claim_ids]
```

Drafts retain their observed vocabulary/reference coordinate; admission still
checks current state and reports stale inputs. Operational queues, signing and
write admission retain their current authority/evidence checks; a pinned reading
context does not rewind operational state.

World attributes return live Claim contenders rather than silently selecting a
scalar. Use `world.prefetch(subjects=(...), predicates=(...))` for bounded reads
of known selections, then inspect each Claim's value and verdict; when only
values and verdicts are needed, `world.values(subjects=(...), predicates=(...))`
returns them through `query` without full Claim views, overturned and ineligible
contenders included. To find something by name across kinds, grep the exported
floor under `.cruxible/floor/` and pass the reference you find to `cx.get(...)`.
A returned
Claim's `subject` path can be passed directly to `cx.claim(subject=...)` or a
changeset Claim writer when revising it. Acceptance and
evidential support are distinct: an accepted Claim may remain unsupported under
its evidence policy.

File-backed authoring requires a declared `.cruxible/files.yaml` catalog in the
workspace. Supplying a body with `self_source` is an explicit self-assertion, not
an observation of an independent source. The SDK's `derived_by()` method raises
`CapabilityNotServed`; it is not a supported derivation writer.

### Review and approve an exact candidate

Save `intent.intent_id` after preparation. After a process interruption, reopen
the daemon-owned work through the same instance and authenticated actor:

```python
intent = cx.resume_intent(saved_intent_id)
if intent.refused:
    print(intent.diagnostics)
proposal = intent.proposal  # Last observed proposal, without another HTTP call.
status = intent.status()    # Explicitly check the current lifecycle state.
```

Resuming reads the latest revision and persisted preflight diagnostics. It does
not prepare again, submit, approve, accept, or refresh the local floor. In
particular, recover an uncertain submission this way before deciding what to do
next. Python call-site locations and response-only lint warnings are not persisted
and are unavailable on the reopened handle. Review tokens are also process-local;
review the proposal again before signing in a new process.

The signer is an `ApprovalSigner` for an existing accepted principal:
`cx.signer("reviewer")` opens that principal's key on disk by the lookup order
in [`Cruxible.signer`](#api-cruxible-signer), or your operator supplies one.
Signing is local: no private key bytes are sent to the daemon, and connecting
grants no approval authority. Under independent approval the approver is not
the proposal's author, so run this on the reviewer's connection
(`Cruxible.connect(principal_id="reviewer")`) with `configured_signer =
cx.signer()`.

```python
proposal = cx.proposal(intent.status().proposal_id)
reviewed = proposal.review()
review = reviewed.details  # Inspect all members, evidence, governance and provenance.
# After deciding to approve this exact candidate. The approval that completes
# it activates it; approval.not_activated says why not otherwise.
approval = proposal.approve(signer=configured_signer, reviewed=reviewed)
# To keep acceptance a separate decision, sign with hold=True, then later:
# receipt = cx.activate(proposal.proposal_id)
cx.refresh()
```

`ReviewedProposal` is a process-local, originating-session/instance-bound snapshot.
`details` returns a fresh copy; editing it cannot alter the approved candidate.
The token binds identity, not proof that a human or agent actually read it.
The helper obtains fresh governance/challenge data, checks the reviewed candidate,
root and signer, verifies the local signature and submits it. It activates only
a candidate this approval completes, when the caller's tier may activate and
`hold` is not set; it never refreshes the local floor. The authenticated submitter may differ from the signer.

This convenience path requires a complete unredacted review. An
`ApprovalReviewMismatch` includes a repair instruction and never automatically
reviews or signs a replacement candidate. If the receipt check fails after
submission, inspect proposal status before retrying. Existing raw
`CruxibleClient` review/challenge/attestation APIs remain available for advanced
external signing and partial-visibility workflows under the server's policy.

For operator configuration, `LocalEd25519ApprovalSigner.open(...)` takes an explicit
principal ID, private key path, expected public key, and forbidden custody roots.
It preserves existing file permissions, nonsymlink/no-follow reads, and key checks
on every signature. The `ApprovalSigner` protocol is also the seam for a separately
provided signer backend; hardware and broker implementations are not included.

The [complete disposable example](https://github.com/cruxible-ai/cruxible/blob/main/packages/cruxible-client/examples/claim_review_repair.py) authors a
source-backed Claim, prompts for review and acceptance, reads its World state,
detects changed source evidence with free audit/`next`, and repairs the same Claim.
It needs an initialized disposable instance and operator-provisioned signer;
it does not bootstrap authority. World's qualified Claim IDs can be passed
directly to `revises` and `dispositions`; duplicate normalized keys are refused.

### Complete local Procedure preview

This example needs no daemon and invokes no provider:

```python
from cruxible_client.authoring.procedures import Sequence, item

sequence = Sequence(
    "catalog.acme-discontinued",
    params={"path": "string{min_len: 1, max_len: 256}"},
    slots={"read": {"capability": "workspace.file@1"}},
)
listing = sequence.call(
    "listing", slot="read", captures={"capture": "catalog.acme-discontinued"},
    input={"logical_source": "acme.discontinued", "relative_path": sequence.params["path"]},
)
parts = sequence.extract("parts", capture=listing["capture"], records="parts")
sequence.claims(
    ({"type": "catalog.part.discontinued", "value": True,
      "rationale": "Listed in Acme's discontinued-parts file."},),
    for_each=parts["records"],
    subject={"kind": "catalog.part", "key": {"name": item("key", "part")}},
)
preview = sequence.preview()
preview.errors          # ()
preview.authority       # 'settle'
preview.pending_checks  # what only prepare and admission can check: capability pins, values, budgets
spec = sequence.spec()  # the ProcedureSpec every surface submits
```

With an existing `cx`, `cx.procedure(definition=sequence).prepare()` creates and
preflights an authoring intent. Submission, review, approval where required,
and acceptance remain separate operations. To include related definitions,
use `cx.changes(rationale=...).procedure(definition=sequence)` before preparing
the changeset.

Kit and provider upgrades return `automation_carries` alongside `repins`/`moved`
and true retirement `stops`. Its discriminated `kind` is `line` (successor arrives
`disabled`) or `mandate` (same-name propose successor, with `loses_settle` and a
Subject-creation namespace limitation when applicable). `phase="planned"` has no
final digests before provider installation; `phase="validated"` names the exact
successors. Triggers stay unchanged. Procedure-definition changes carry automation
too. Use `line.enable()` to resume and ordinary Mandate authoring/approval to
restore settle. `--keep-build` preserves automation when its Procedure is unchanged.
