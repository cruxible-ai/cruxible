---
name: automate-state
description: Author or adapt requested Cruxible Procedures, Lines, Triggers, Mandates and Runbooks for repeatable work.
---

# Automate state

> Primary path: `cruxible` CLI, typed Python SDK (`cruxible python`, `cruxible stub --out .cruxible/world.pyi`), Workspace Floor (`.cruxible/floor/`), and offline docs (`cruxible docs list|show|search`). MCP is optional for MCP-only clients.

Procedures and Lines keep accepted state aligned with reality at zero LLM tokens so new Captures and observation Claims confirm standing beliefs or wake `cruxible next` for review.

## 1. Inspect live definitions and docs first

- Check `cruxible orient`, `cruxible orient --section capabilities`, `cruxible next`, and `.cruxible/floor/changes/INDEX`.
- Register governed inputs with `cruxible source add PATH...` (workspace/remote) or `cruxible source ingest PATH` (CAS snapshots up to 16 MiB).
- Read exact construct rules offline with `cruxible docs show lines-and-automation --sections`, `cruxible docs show lines-and-automation#a-pure-provider-in-one-file`, or `cruxible docs search <query>`.

## 2. Core design boundaries

- **Procedures** are deterministic graphs over accepted state (state taps) and versioned **capabilities** (never concrete providers). Keep complex parsing, filtering, experiments, and scoring in Python providers rather than large graphs.
- **Lines** bind each capability slot to a provider operation under a **Mandate** ceiling. Facts copied from sources settle under observation Mandates; judgments always need review.
- **Triggers** fire on time (cron/cadence), `capture_landing`, `generation_accepted`, or window close. **Runbooks** order Line runs and actions without widening authority.

## 3. Pure `@derive` providers and `cx.change_set(...)`

- Write pure computation as one Python file of `@derive` functions (`cruxible-provider-runtime>=0.6.0`), taking `CaptureView` inputs and returning `derived_capture` / `view.derive(...)` as a `procedure_output` Capture so rich reports stay Captures while Claims hold coarse durable facts.
- Package and install from the workspace with `cruxible provider publish FILE` (or `--move` after an edit to register the new build and move Lines in one proposal, keeping observation settle and enablement when no operation widens). `--declares FILE` supplies only `contracts` and `capture_kinds`; capabilities are authored on the instance and must declare `pure`.
- Author Contracts, `pure` Capabilities, CaptureContracts, Procedures (`ProcedureSequence`), Lines, Mandates, and Triggers atomically in Python via `cx.change_set(rationale=...)` with `.contract(...)`, `.capability(...)`, `.capture_contract(...)`, `.procedure(...)`, `.line(...)`, `.procedure_mandate(...)`, and `.trigger(...)` using top-level `cruxible_client` exports.

## 4. Review, grants, and rollout

- Kit automation templates are inert until tailored and submitted. Never self-approve: an independent `reviewer` principal inspects `cruxible proposal review ID` (`--json` is compact by default; expand with `--include-changes` or `--expand all`) and approves.
- After acceptance, run `cruxible runbook preview <start>`, then `cruxible runbook run <start>` when authorized.
- Grant observation settle explicitly (`cruxible line grant LINE --settle-observations`, or `scope: "observations"` with span `expires: "90d"`) and enable scheduled execution separately (`cruxible line enable LINE... --runbook RUNBOOK`).

Follow the [copy-in rule](references/copy-in.md), [guarded edits](references/concurrent-edits.md), and [governance](references/governance-flow.md).
