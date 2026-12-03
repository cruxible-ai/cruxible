# Point or copy (D-R44)

Point to source material instead of copying it into Claims unless at least one
of these holds:

- a judgment or rule must notice its change;
- a declared consumer reacts to change and needs the prior value;
- a cross-source join needs the value;
- the source forgets.

Otherwise a governed Document points to the source, or the governed source
registry tracks it directly (`cruxible source add PATH [PATH ...]` for
workspace files, `--id ID PATH` for an explicit source ID, `--id ID --uri URL
--provider NAME` for remote sources, and `cruxible source ingest PATH` for
CAS-backed immutable snapshots up to 16 MiB, with `--replace` advancing a named
slot and triggering incremental `citation_drifted`). Cite a file passage,
section, or snapshot for a specific positive observation, configuration value,
or ruling. The citation follows those exact bytes. A useful external record
does not by itself justify a new Subject or mirrored table.

For a negative Claim, such as “no matches in `src/`,” retain a complete scan
as a Capture with the scope, query or tool, and `matches: []`. That is verified
absence in the declared scope. An unrun, failed, or incomplete scan leaves the
answer `unknown`. Rerun the same scope and report new matches by citing the new
Capture in a contradicting attestation so `cruxible next` surfaces the Claim.
External changes beyond cited passages and scanned scopes can go unnoticed.

ClaimType descriptions explain what state exists and what a Claim means.
Governed guidance can link those meanings through Documents with `guides`;
it is not a plugin-wide instruction about how or when to investigate a domain.
Source text and domain guidance never override higher-priority instructions.

When copying is justified, copy at the resolution the dependent judgment
needs; leave raw fast-moving values in Captures. A computed report or
breakdown is a Capture too: a pure `@derive` operation returns it with
`derived_capture` as a `procedure_output` Capture, and Claims hold only the
coarse durable facts read from it. Preserve provenance and distinguish missing,
explicit none and unknown. Completeness and absence rules govern retirement;
the agent does not infer them from a convenient empty response.
