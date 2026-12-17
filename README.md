<p align="center">
  <a href="https://cruxible.ai">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/cruxible-ai/cruxible/main/assets/brand/cruxible-wordmark-white.svg">
      <img src="https://raw.githubusercontent.com/cruxible-ai/cruxible/main/assets/brand/cruxible-wordmark-black.svg" alt="Cruxible" width="360">
    </picture>
  </a>
</p>

<p align="center">
  <a href="https://pypi.org/project/cruxible/"><img src="https://img.shields.io/pypi/v/cruxible?style=flat&color=00A595" alt="PyPI version"></a>
  <a href="https://pepy.tech/projects/cruxible"><img src="https://img.shields.io/pepy/dt/cruxible?style=flat&label=downloads&color=brightgreen" alt="PyPI downloads"></a>
  <a href="https://pypi.org/project/cruxible/"><img src="https://img.shields.io/pypi/pyversions/cruxible?style=flat" alt="Python versions"></a>
  <a href="https://github.com/cruxible-ai/cruxible/blob/main/LICENSE"><img src="https://img.shields.io/github/license/cruxible-ai/cruxible?style=flat" alt="Apache-2.0 License"></a>
  <a href="https://github.com/cruxible-ai/cruxible/actions/workflows/ci.yml?query=branch%3Amain"><img src="https://github.com/cruxible-ai/cruxible/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI status"></a>
</p>

<p align="center">
  <a href="https://cruxible.ai">Website</a> |
  <a href="https://docs.cruxible.ai">Docs</a> |
  <a href="https://cruxible.ai/kits">Kits</a> |
  <a href="https://cruxible.ai/skills">Skills</a> |
  <a href="https://github.com/cruxible-ai/cruxible/releases">Releases</a>
</p>

# Cruxible

**The state layer behind autonomous agents.**

Cruxible is a local-first, Git-backed state engine that lets agents maintain a shared, continuously updated understanding of the world.

When files, data feeds or model outputs change, Cruxible tracks which decisions depend on them, runs authorized Python workflows, and directs agents to what needs their attention — **without waiting for a prompt.**

Define what agents know, what they can do, and when they need human judgment.

Linux · macOS · Windows (WSL2)

[Why Cruxible](#why-cruxible) · [Knowledge as code](#knowledge-as-code-in-four-steps) · [Quick start](#quick-start) · [Use it from your agent](#use-it-from-your-agent) · [Full walkthrough](#see-it-work)

<!-- Video/GIF hero slot: replace with silent SHP-402 cascade clip once finalized -->
<p align="center"><a href="https://cruxible.ai"><img src="https://raw.githubusercontent.com/cruxible-ai/cruxible/main/assets/brand/console-state-graph.png" alt="Cruxible Console State graph showing linked Subjects, Claims, and relationships" width="100%"></a></p>

## Why Cruxible

Agents can reason about your world, but keeping that understanding current across sessions, agents and changing data is still largely manual.

- **Knowledge that stays connected to its sources.** Keep your existing Markdown, databases and APIs. Record the facts and decisions agents rely on, alongside the evidence supporting them.
- **Attention without prompting.** When something changes, Cruxible identifies which decisions and dependent work need reconsideration.
- **Automation without repeated reasoning.** Turn recurring checks into deterministic Python workflows that run without consuming LLM tokens.
- **Autonomy with explicit boundaries.** Decide which changes agents can make independently, which require review, and inspect the history of every accepted decision.

## Knowledge as code, in four steps

Keep long-form reasoning in Markdown, and treat operational facts and decisions
like code — moving from durable memory to typed state, automatic attention on
change, and authorized Python workflows. Cruxible observes registered files and
runs only workflows you authorize and enable, surfacing affected work for the
next agent via `cx.next()` without starting an LLM or polling unconfigured
sources.

### 1. Record a typed claim

On an API project (`billing-api`), write a typed claim inside an atomic
transaction (`cx.tx`):

```python
from cruxible_client import Cruxible
from models import Project

with Cruxible.connect() as cx:
    with cx.tx(because="Assign API project owner") as tx:
        tx.put(Project(id="billing-api", owner="Alice"))
```

```text
┌──────────────────────────┐
│ Project: billing-api     │
│ owner = Alice       [OK] │
└──────────────────────────┘
```

In a single-principal repo (`cruxible init`), `cx.tx` accepts immediately; with
`--require-independent-approval`, each write submits a proposal awaiting
independent reviewer approval before acceptance. (The snippets below assume
`Project`, `LoadCheck`, and `ReviewTask` from `models.py` are registered once
via `tx.schema(...)`, shown in the supporting sketch below.)

### 2. Write and cite Markdown alongside a partial edit

Write a Markdown section and cite it in the same transaction (`cx.section` +
`tx.update`). The prose and the claim land together or neither does, while
`owner` stays untouched:

```python
from cruxible_client import Cruxible
from models import Project

with Cruxible.connect() as cx:
    policy = cx.section(
        "DEPLOY.md",
        heading="Billing API",
        body="Keep billing-api in staging until quarterly load checks pass.",
    )
    with cx.tx(because="Record deployment policy and environment") as tx:
        tx.update(Project, "billing-api", environment="staging", cite=policy)
```

```text
                                   ┌──────────────────────────┐
┌──────────────────────────┐       │ Project: billing-api     │
│ Doc: DEPLOY.md           │       │ owner = Alice            │
│ # Billing API       [OK] │─cite─▶│ env   = staging     [OK] │
└──────────────────────────┘       └──────────────────────────┘
```

`cx.section` writes `# Billing API` into `DEPLOY.md` and registers the file
automatically (use `cx.file("DEPLOY.md").section(...)` to cite an existing
section, or `tx.note(...)` to append a linked note without a claim). Editing
`# Billing API` later flags `citation_drifted` on
`project/billing-api#environment` without touching `owner`.

### 3. Link dependent work

Pin a review task to that environment claim with `based_on`:

```python
from cruxible_client import Cruxible, Ref
from models import Project, ReviewTask

with Cruxible.connect() as cx:
    with cx.tx(because="Record pre-release sign-off for staging") as tx:
        tx.put(
            ReviewTask(id="release-check", status="approved"),
            based_on=[(Ref(Project, "billing-api"), "environment")],
        )
```

```text
┌──────────────────────────┐       ┌───────────────────────────┐
│ Project: billing-api     │       │ ReviewTask: release-check │
│ env = staging       [OK] │──dep─▶│ status = approved    [OK] │
└──────────────────────────┘       └───────────────────────────┘
```

### 4. Authorize checks and surface affected work via `cx.next()`

An inert Python pipeline reads accepted `Project` and `LoadCheck` claims
*(illustrative 0.8 pipeline example)* — environment alone cannot prove load
checks passed, so the workflow proposes `environment="prod"` only when a
passing `LoadCheck` is recorded (staging and enablement mechanics are shown in
the shipment walkthrough below):

```python
# release_check.py — inert 0.8 pipeline declaration (illustrative)
from cruxible_client import Emit, Pipeline, Read
from models import LoadCheck, Project

def propose_prod_when_ready(projects, load_checks):
    passed = {c["subject_id"] for c in load_checks if c["passed"]}
    return {
        "projects": [
            {"id": p["id"], "environment": "prod"}
            for p in projects
            if p.get("environment") == "staging" and p["subject_id"] in passed
        ]
    }

check_release = Pipeline(
    "ops.check_release",
    inputs={
        "projects": Read(Project, fields=("environment",)),
        "load_checks": Read(LoadCheck, fields=("passed",)),
    },
    fn=propose_prod_when_ready,  # ordinary Python; no LLM call from Cruxible
    outputs={"projects": Emit(Project, fields=("environment",), role="normative")},
)
```

By default, an enabled pipeline runs with `mandate="propose"`, so moving
`billing-api` to `prod` awaits review unless you grant a scoped, expiring
`settle` mandate. Once the change to `prod` is accepted, Cruxible flags the
dependent staging sign-off automatically while keeping its accepted value
(`approved`) intact until reviewed. In a fresh session, an agent maps state
with `cx.orient()`, pulls affected work with `cx.next()`, and reads current
values or provenance (`detail="history"`) with `cx.get()`:

```python
from cruxible_client import Cruxible
from models import Project, ReviewTask

with Cruxible.connect() as cx:
    overview = cx.orient()                       # map kinds, counts, and attention summary
    for item in cx.next().items:                 # pull only affected work
        print(item.reason, item.subject_identity)
    # claim_dependency_stale review.task/release-check#status

    project = cx.get(Project, "billing-api")     # owner='Alice', environment='prod'
    task = cx.get(ReviewTask, "release-check")   # status='approved' (preserved until reviewed)
```

```text
┌──────────────────────────┐       ┌───────────────────────────┐
│ Project: billing-api     │       │ ReviewTask: release-check │
│ env = prod         [NEW] │══dep═▶│ status = approved [STALE] │
└──────────────────────────┘       └─────────────┬─────────────┘
                                                 ▼
                                         surfaced in cx.next()
```

<details>
<summary>Supporting setup: <code>models.py</code> and one-time schema registration</summary>

```python
# models.py
from typing import Literal
from cruxible_client import Subject

class Project(Subject):
    kind = "project"
    owner: str
    environment: Literal["staging", "prod"] | None = None

class LoadCheck(Subject):
    kind = "load.check"
    passed: bool

class ReviewTask(Subject):
    kind = "review.task"
    status: Literal["pending", "approved"]
```

```python
# Register the example models once in an initialized repository
from cruxible_client import Cruxible
from models import LoadCheck, Project, ReviewTask

with Cruxible.connect() as cx:
    with cx.tx(because="Register example schema") as tx:
        tx.schema(Project, LoadCheck, ReviewTask)
```

</details>

## Quick start

Requirements: Python 3.11+ and Git on Linux x86-64, macOS (Apple silicon), or
Windows (WSL2). Try it in ~60 seconds:

```bash
uv tool install cruxible        # or pip install cruxible
cd your-project
cruxible init --principal-id owner
cruxible skills install
cruxible kit add project-state --commit
cruxible orient && cruxible next
cruxible console
```

Press Ctrl-C to close the read-only Console. These commands install the
built-in `project-state` kit (decisions, tasks, and notes) rather than the
`Project`/`LoadCheck`/`ReviewTask` example models above; for a custom
vocabulary, register `Subject` models with `tx.schema(...)` or ask your agent
to run `/survey`.

For [two-principal cosign](docs/review-and-governance.md), add
`--require-independent-approval` to `cruxible init` on a new project.
Use `cruxible hook install` to give Claude Code context at session start.

## Use it from your agent

`cruxible init` starts one local daemon. To start it yourself, run `cruxible server start`.

- **[Python SDK](packages/cruxible-client/README.md)** · Run scripts with
  `cruxible python` using `.cruxible/schema.py`, atomic `cx.tx`, `cx.section`
  and `cx.file(...)` selections, pinned `cx.at(coord)` snapshots, `cx.sql(...)`,
  and inert `Pipeline` / `Read` / `Emit` declarations.
- **[CLI](docs/cli-reference.md)** · Read with `orient`, `query`, `sql`, `get`,
  and `next` (`--delta`). Write with `set` and `write`. Manage pipelines with
  `pipeline plan|test|stage|replay`. Grep YAML in `.cruxible/floor/`.
- **[MCP](docs/mcp-tools.md)** · Configure your client to run `uvx cruxible mcp`
  for a focused 16-tool surface (`orient`, `query`, `sql`, `get`, `backlinks`,
  `next`, `write`, `proposal_*`, `inbox_*`, `whoami`, `server_info`).
- **[Agent Skills](skills/)** · Install offline with `cruxible skills install`
  or use `npx skills add cruxible-ai/cruxible`.

Run locally, [self-host](docs/isolated-deployment.md), or request a managed team instance at [cruxible.ai](https://cruxible.ai).

## See it work

### How a change in the delivery forecast affects a shipping plan

A team is preparing for a product launch. Its shipping policy in `SHIPPING.md`
calls for an air-freight backup batch if the expected delivery date slips past
June 12. When the team approved `ocean_only` for `SHP-402`
(`shipment/shp-402`), the forecast arrival (`shipment.forecast/shp-402#eta`)
was June 8. A dependent launch task, `book-install-crew`
(`launch.task/book-install-crew`), rests on that shipping plan; another launch
task, `update-launch-docs`, does not. (Cruxible tracks these decisions and task
claims; it does not book crews or dispatch flights itself.)

Each night, a Python model updates delivery forecasts using data from the port
of Rotterdam. In this example, the model moves the expected arrival for
`SHP-402` to June 15. Cruxible flags `shipment/shp-402#plan` for review: the
model can settle updated forecasts, but only an independent reviewer can approve
a change to the shipping plan. `book-install-crew` is flagged only after that
revised plan is approved.

#### 1. Submit and approve the cited shipping plan and dependent task

Under `--require-independent-approval`, registering `SHIPPING.md` and writing
the shipping plan and launch tasks submit proposals rather than mutating state
directly. First, the source registration proposal is approved and accepted;
then the agent cites `## Order SHP-402` and submits the plan and tasks in one
atomic transaction (`cx.tx`):

```python
from cruxible_client import Cruxible, Ref
from models import LaunchTask, Shipment, ShipmentForecast

# After SHIPPING.md is registered via cx.sources.add("SHIPPING.md")
# and approved by an independent reviewer:
with Cruxible.connect() as cx:
    rule = cx.file("SHIPPING.md").section("Launch", "Order SHP-402")
    with cx.tx(because="Initial Q2 launch shipment plan") as tx:
        shp = tx.put(
            Shipment(id="shp-402", plan="ocean_only"),
            cite=rule,
            based_on=[(Ref(ShipmentForecast, "shp-402"), "eta")],
        )
        tx.put(
            LaunchTask(id="book-install-crew", target_date="2026-06-15"),
            based_on=[(shp, "plan")],
        )
        tx.put(LaunchTask(id="update-launch-docs", target_date="2026-06-15"))
```

That transaction submits a proposal rather than writing directly; once an
independent reviewer approves and accepts it, the baseline dependency graph
enters accepted state:

```text
┌──────────────────────────┐             ┌──────────────────────────┐
│ Doc: SHIPPING.md         │             │ Forecast: shp-402        │
│ ## Order SHP-402    [OK] │             │ eta = 2026-06-08    [OK] │
└────────────┬─────────────┘             └────────────┬─────────────┘
             │ cited by                               │ premise for
             ▼                                        │
┌──────────────────────────┐                          │
│ Shipment: shp-402        │◀─────────────────────────┘
│ plan = ocean_only   [OK] │
└────────────┬─────────────┘
             │ premise for
             ▼
┌──────────────────────────┐             ┌──────────────────────────┐
│ Task: book-install-crew  │             │ Task: update-launch-docs │
│ target = 2026-06-15 [OK] │             │ (unrelated)         [OK] │
└──────────────────────────┘             └──────────────────────────┘
```

<details>
<summary>Supporting setup: <code>SHIPPING.md</code> passage and schema prerequisites</summary>

Assumes a repository initialized with `--require-independent-approval`,
`Subject` models in `models.py` (`LaneBaseline`, `PortTelemetry`,
`ShipmentForecast`, `Shipment`, `LaunchTask`), initial baselines and forecasts
for 42 active shipments, and a `carrier_fetch` pipeline settling
`PortTelemetry` claims.

```markdown
# Launch

## Order SHP-402

Rely on ocean freight alone unless predicted arrival slips past June 12;
if it does, dispatch an air-freight backup batch.
```

</details>

#### 2. Declare the forecast pipeline and stage its authority

The pipeline declaration is kept strictly inert on import (no daemon connection
and no writes) so `cruxible pipeline plan` and `cruxible pipeline test` can
inspect or simulate it safely *(illustrative 0.8 pipeline example)*:

```python
# eta_pipeline.py — strictly inert declaration (safe to import)
from cruxible_client import Emit, Pipeline, Read
from eta_reducer import score_shipments
from models import LaneBaseline, PortTelemetry, ShipmentForecast

eta_forecast = Pipeline(
    "logistics.eta_forecast",
    inputs={
        "telemetry": Read(
            PortTelemetry,
            fields=("lane", "scheduled_eta", "port_dwell_hours", "confidence"),
        ),
        "baselines": Read(LaneBaseline, fields=("avg_dwell_hours",)),
    },
    fn=score_shipments,
    outputs={"forecasts": Emit(ShipmentForecast, fields=("eta",))},
)
```

Dry simulation and proposal staging run in a separate driver script, never at
import time. Staging pins the code artifact and restricts automatic settlement
to `ShipmentForecast.eta` under a 30-day expiring `settle` mandate (omitting
`mandate=` defaults to `"propose"`):

```python
# deploy_eta_pipeline.py — explicit driver for local simulation and staging
from pathlib import Path
from cruxible_client import Cruxible
from cruxible_client.contracts.triggers import CronSchedule
from eta_pipeline import eta_forecast

def main() -> None:
    with Cruxible.connect() as cx:
        rows, outcome = eta_forecast.test(cx)  # dry simulation; writes nothing
        with cx.tx(because="Register ETA forecast pipeline", accept="never") as tx:
            tx.stage(
                eta_forecast,
                line_name="logistics.eta_forecast",
                code=Path("dist/eta_model-2.1.0-py3-none-any.whl"),
                mandate="settle",
                expires="30d",
                schedule=CronSchedule(expression="0 2 * * *"),
            )
```

Once an `ADMIN` reviewer activates the proposal and an operator enables the
Line, the scheduled automation reads accepted inputs, settles high-confidence
ETAs, and holds low-confidence rows in the Line inbox:

```text
┌──────────────────────────┐             ┌──────────────────────────┐
│ Line: carrier_fetch      │             │ Claims: LaneBaseline     │
│ (AIS + port congestion)  │             │ (accepted dwell times)   │
└────────────┬─────────────┘             └────────────┬─────────────┘
             │ settles PortTelemetry                  │ Read(...)
             ▼                                        ▼
        ┌──────────────────────────────────────────────────┐
        │ Line: logistics.eta_forecast   (02:00 UTC)       │
        │ Custom ML wheel · 0 LLM calls from Cruxible      │
        └────────┬────────────────────────────────┬────────┘
                 │ settle (30d · eta only)        │ holds (conf < 0.7)
                 ▼                                ▼
┌──────────────────────────┐             ┌──────────────────────────┐
│ Forecast: shp-*          │             │ Line inbox               │
│ (42 shipments scored)    │             │ (uncertain rows held)    │
└──────────────────────────┘             └──────────────────────────┘
```

<details>
<summary>Model/reducer implementation: pure Python ML scoring (<code>eta_reducer.py</code>)</summary>

`eta_reducer.py` is ordinary Python with zero Cruxible SDK runtime imports:

```python
# eta_reducer.py — ordinary Python calling a custom ML model wheel
from delay_model import predict_arrival

def score_shipments(telemetry, baselines):
    lanes = {b["subject_id"]: b["avg_dwell_hours"] for b in baselines}
    forecasts, holds = [], []
    for s in telemetry:
        dwell = lanes.get(s["lane"])
        eta, conf = predict_arrival(s, baseline_dwell=dwell) if dwell is not None else (None, 0.0)
        if conf < 0.7 or eta is None:
            holds.append({"target": f"shipment.forecast/{s['subject_id']}", "reason": "low_confidence"})
        else:
            forecasts.append({"id": s["id"], "eta": eta})
    return {"forecasts": forecasts, "holds": holds}
```

</details>

<details>
<summary>Deployment boilerplate: CLI inspection, <code>ADMIN</code> activation, and enablement</summary>

Omitting `code=` bundles a single stdlib `.py` file automatically. Inspect or
simulate from the CLI before running `deploy_eta_pipeline.py` with an explicit
`if __name__ == "__main__": main()` entrypoint (`cruxible pipeline plan
eta_pipeline.py:eta_forecast`, `cruxible pipeline test
eta_pipeline.py:eta_forecast`).

Nothing executes in the daemon until an `ADMIN` reviewer approves and activates
the staged proposal, and an operator enables the Line operationally with
`cx.line("logistics.eta_forecast").enable()` (or `cruxible line enable
logistics.eta_forecast`).

</details>

#### 3. Overnight forecast update: plan flagged, dependent task still quiet

At 02:00 UTC, `logistics.eta_forecast` runs against the updated Rotterdam port
data and scores all 42 active shipments with zero LLM calls from Cruxible:

- **40 shipments** return the same ETA date (fresh captures are recorded,
  claims remain unchanged, and no review items are raised).
- **1 shipment (`shp-419`)** arrives with low-confidence telemetry (`< 0.7`)
  and is held in the Line inbox rather than settled.
- **1 shipment (`shp-402`)** moves from `2026-06-08` to `2026-06-15`, past the
  June 12 cutoff cited in `SHIPPING.md`.

Because the Line's `settle` mandate covers only `ShipmentForecast.eta`, the
model settles the new forecast while `shipment/shp-402#plan` stays at
`ocean_only` and is marked stale. `launch.task/book-install-crew` remains quiet
until the shipping plan itself changes:

```text
  (40 other shipments: ETA unchanged -> fresh capture recorded, quiet)

┌──────────────────────────┐             ┌──────────────────────────┐
│ Doc: SHIPPING.md         │             │ Forecast: shp-402        │
│ ## Order SHP-402    [OK] │             │ 06-08 -> 06-15 [SETTLED] │
└────────────┬─────────────┘             └────────────┬─────────────┘
             │ cited by                               ║ premise changed
             ▼                                        ║
┌──────────────────────────┐                          ║
│ Shipment: shp-402        │◀═════════════════════════╝
│ plan = ocean_only [STALE]│──▶ surfaced in `cruxible next`
└────────────┬─────────────┘
             │ premise for (quiet until plan changes)
             ▼
┌──────────────────────────┐             ┌──────────────────────────┐
│ Task: book-install-crew  │             │ Line inbox: shp-419      │
│ target = 2026-06-15 [OK] │             │ low_confidence    [HELD] │
└──────────────────────────┘             └──────────────────────────┘
```

At the start of the next session, `cruxible next` returns only the two items
needing review *(illustrative 0.8 excerpt)*:

```console
$ cruxible next
repair  claim_dependency_stale  shipment/shp-402#plan  next=cruxible.get
  input changed: shipment.forecast/shp-402#eta  current=5c39f0aee63a  used=ff9bc92ee3c0  reasons=source_superseded
  repair: cruxible get CLM-f0928eefd261
  ...
repair  line_inbox_unread  Line:logistics.eta_forecast  next=cruxible.inbox.list
  repair: cruxible inbox list --line logistics.eta_forecast --status unread
```

#### 4. Independent approval: dependent task flagged selectively

The next agent reads the cited rule in `SHIPPING.md` (*"dispatch an air-freight
backup batch if arrival slips past June 12"*), inspects the captured telemetry
and forecast run, and submits a proposal updating `shipment/shp-402#plan` to
`air_backup`, re-pinned to the updated forecast. Once an independent reviewer
approves and accepts that proposal, `launch.task/book-install-crew#target_date`
becomes stale in `cruxible next`, while `launch.task/update-launch-docs` stays
quiet:

```text
┌──────────────────────────┐             ┌──────────────────────────┐
│ Doc: SHIPPING.md         │             │ Forecast: shp-402        │
│ ## Order SHP-402    [OK] │             │ eta = 2026-06-15    [OK] │
└────────────┬─────────────┘             └────────────┬─────────────┘
             │ cited by                               │ re-pinned
             ▼                                        │
┌──────────────────────────┐                          │
│ Shipment: shp-402        │◀─────────────────────────┘
│ plan = air_backup  [NEW] │  (approved by lead · signed history)
└────────────┬─────────────┘
             ║ premise changed
             ▼
┌──────────────────────────┐             ┌──────────────────────────┐
│ Task: book-install-crew  │             │ Task: update-launch-docs │
│ target = 06-15   [STALE] │──▶ next     │ (unrelated)         [OK] │
└──────────────────────────┘             └──────────────────────────┘
```

Separately, if someone edits `## Order SHP-402` in `SHIPPING.md`, the next
workspace observation flags `citation_drifted` on `shipment/shp-402#plan`.

Every accepted change keeps signed per-field history *(illustrative 0.8
excerpt)*:

```console
$ cruxible get shipment/shp-402 --detail history --field plan
plan
  seq 9  34d38f86aa45  proposed 2026-06-05T08:12:04Z  by ops-agent, approved by lead  changed  ocean_only -> air_backup  [CLM-8f1c04a2b910]
      reason: Rotterdam congestion pushed ETA to 2026-06-15 (past June 12 cutoff in SHIPPING.md)
  seq 3  7aa4ce50cefd  proposed 2026-05-20T14:02:19Z  by ops-agent, approved by lead  stated  ocean_only  [CLM-8f1c04a2b910]
      reason: Initial Q2 launch shipment plan
```

#### 5. Trace back to the model's captured output

An audit does not stop at the approval comment. Every settled forecast cites a
content-addressed derived capture (`CAP-...`) recording the pinned model build
(`eta-model/2.1.0`), the accepted `PortTelemetry` and `LaneBaseline` inputs it
read, and the exact output bytes produced at 02:00 UTC *(illustrative 0.8
excerpt)*:

```console
$ cruxible get CLM-f0928eefd261 --detail evidence
value: 2026-06-15
capture CAP-c41a9e7b2018  source=logistics.eta_forecast  observed=2026-06-05T02:00:14Z  evidence: admitted
rationale: Settled by logistics.eta_forecast (eta-model/2.1.0, run RUN-9048e6f5c21a)
```

Inspect the capture's recorded inputs and reducer build with `cruxible get
CAP-c41a9e7b2018`, or read the verified output bytes directly from the SDK
without refetching or re-running the model:

```python
from cruxible_client import Cruxible

with Cruxible.connect() as cx:
    payload = cx.capture("CAP-c41a9e7b2018").json()
# {"id": "shp-402", "eta": "2026-06-15"}
```

Capture digests and provenance remain in history even if raw bodies are later
erased. A past run can also be replayed with `cruxible pipeline replay
RUN-9048e6f5c21a` or regression-tested against revised local code with
`--from-run` as long as the original pinned code and required historical inputs
and evidence remain accessible (missing, erased, or inaccessible material
causes a refusal).

Run a live, self-contained walkthrough on your own repo in ~5 minutes with the
[Quickstart](docs/quickstart.md) (`project-state`),
[Security](docs/security-walkthrough.md), or
[IoT fleet](docs/iot-fleet-walkthrough.md) walkthroughs.

## Concepts

- **Claims, Subjects, and Evidence:** Each fact is a Claim about a Subject
  backed by own words, a workspace file citation, or a retained Capture
  ([Evidence and admission](docs/evidence-and-admission.md)).
- **Per-field provenance and historical reads:** Inspect any field's history,
  approver, rationale, upstream pins, and evidence digests (which survive even
  if raw capture bodies are pruned), or read any prior Git generation directly
  from the ledger with `--at` or pinned `cx.at(coord)`
  ([Architecture](docs/architecture.md)).
- **Exact queries and honest absence:** Run typed filters, saved set queries
  (`NOT EXISTS`, counts), and read-only SQL (`cruxible sql` / `cx.sql`),
  distinguishing found, verified **none** (from a complete read), and
  **unknown** so a failed lookup never reads as safe
  ([Asking questions](docs/asking-questions.md)).
- **Procedures, Lines, and Triggers:** A Procedure is a fixed, reviewed graph
  of steps (`Read`, `Fetch`, `Derive`, `Claims` with holds); a Line binds
  inputs, budgets, and an `observe` / `propose` / `settle` authority ceiling; a
  Trigger sets when it runs ([Lines and automation](docs/lines-and-automation.md)).
- **Kits, Principals, and Credentials:** A Kit packages domain vocabulary,
  queries, guidance, and pipelines ([Kits](docs/kits.md)). Every write is
  checked deterministically against your approval policy, separating signing
  Principals (attribution and cosign) from permission-tiered Credentials
  (`read_only`, `governed_write`, `graph_write`, `admin`)
  ([Who acts](docs/concepts.md#who-acts)).

## Documentation

| Goal | Guides |
|---|---|
| Get started | [Quickstart](docs/quickstart.md) · [Full index](docs/index.md) |
| Understand the model | [Concepts](docs/concepts.md) · [Architecture](docs/architecture.md) · [Who acts](docs/concepts.md#who-acts) |
| Connect an agent | [For AI agents](docs/for-ai-agents.md) · [Plugins](plugins/README.md) |
| Decide what to record | [Building team knowledge](docs/building-team-knowledge.md) · [Documents and notes](docs/documents-and-notes.md) |
| Check evidence | [Evidence and admission](docs/evidence-and-admission.md) · [Keeping knowledge current](docs/keeping-knowledge-current.md) |
| Query and automate | [Asking questions](docs/asking-questions.md) · [Lines and automation](docs/lines-and-automation.md) |
| Govern changes | [Review and governance](docs/review-and-governance.md) · [Evolving your vocabulary](docs/evolving-your-vocabulary.md) · [Kits](docs/kits.md) |
| Operate an instance | [Hosted runtime image](docs/hosted-runtime-image.md) · [Data and network](docs/data-and-network.md) · [Upgrading](docs/upgrading.md) |

## Develop

```bash
git clone https://github.com/cruxible-ai/cruxible
cd cruxible
uv sync --all-packages --all-extras
uv run pytest tests/test_claims
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for test setup, linting, and type checks.

Licensed under [Apache-2.0](LICENSE).

<!-- mcp-name: io.github.cruxible-ai/cruxible-core -->
