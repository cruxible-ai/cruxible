"""The floor's README and its changes/ files.

Accepted values come only from the accepted tree. A change's rationale is the
one ``get`` shows: the exact admission that accepted its candidate
(``service.discovery.change_reasons``), shown as attributed rationale, never as
a Claim or proof of adoption. No evidence bodies, working files, or
authoring-intent exhaust are read.
"""

from __future__ import annotations

import json
import re
from collections import ChainMap
from collections.abc import Iterable, Mapping

from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.claim_handles import format_slot_ref
from cruxible_client.contracts.claims import ClaimArtifact, parse_claim
from cruxible_client.contracts.notes import NOTE_PATH_RE, Note, parse_note
from cruxible_client.contracts.primitives import pretty_json
from cruxible_client.contracts.public_names import public_name
from cruxible_core.indexes.history.history_index import AcceptedGenerationLocation, HistoryReader
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.discovery.change_reasons import ChangeReasons

CHANGES_PREFIX = "changes/"
CHANGES_INDEX_PATH = "changes/INDEX"
FLOOR_CHANGES_INDEX_LIMIT = 25
FLOOR_CHANGES_INDEX_MAX_REFS = 5
_CHANGES_INDEX_RATIONALE_CHARS = 200

FLOOR_README = """\
# Cruxible floor

Accepted state as plain files, for grep. Search here; confirm and act with the
verbs. The floor does no matching of its own: grep is the search.

## What to grep

- `current/<kind>/<id>.yaml`: one file per Subject. Its first line is
  `# <ref>  kind=<kind>  changed gen <n>`: the latest accepted generation that
  changed anything the file shows (the Subject, its Claims, the Claims
  pointing at it, the notes about it, or the ClaimTypes naming its fields). Then each field's
  value under its short name, each followed by `# CLM-...`, the Claim that
  states it. A many-valued field, or a single-valued one with several live
  Claims, lists every live value. A Subject-valued field shows the other
  Subject's ref. `flags:` marks a single-valued field holding more than one
  distinct live value `contested`. `incoming:` lists the live edges other
  Subjects point here, one `<field> <- <ref>` line each, so either end of an
  edge greps. `notes:` lists the notes about it, one `<file>#<Heading/Path>`
  locator each (the file by its catalog name): `cruxible section` reads one.
- `current/<kind>/<id>.<field>.txt`: a text value too long to inline, written
  as exact raw UTF-8 bytes with no `#` comment header (excluded from default
  `rg` searches by `.ignore`; read the file directly or run `rg --no-ignore`).
- `current/<kind>/INDEX`: one tab-separated line per Subject of that kind: its
  ref, a title-like value, and its state-like fields.
- `ontology/`: the accepted definitions, live ones only. Each file's first
  line names it, its owner and `changed gen <n>`; `owner=` is `kit=<id>` (an
  installed kit's receipt owns it), `kit=<id> edited` (and the held definition
  differs from what the kit installed) or `local`.
  - `ontology/INDEX`: one tab-separated line per kind a SubjectKind or
    ClaimType names: its identity rule, field count, owner and description.
  - `ontology/kinds/<kind>.yaml`: one card per kind, in the `current/`
    convention (a `#` header line, then YAML): its identity, then under
    `fields:` one entry per field whose key line `  <field>:  # <type>
    <cardinality>  ...` carries its signature (a grep hit on it describes the
    field), with its predicate, owner, evidence, who settles it
    (`settled_by:` a Mandate or `review`) and description;
    `pointed_at_by:` lists the fields of other kinds that point here.
  - `ontology/lines/<name>.yaml`, `ontology/procedures/<name>.yaml`,
    `ontology/mandates/<name>.yaml` (and their `INDEX` files): one compact
    grep-friendly card per live Line, Procedure (inputs, calls, emitted
    ClaimTypes -- no compiled AST), and ProcedureMandate (hoisted
    `scope_defaults` plus one full predicate per line, overriding inline only
    when non-default).
  - `ontology/claim-types/INDEX`, `ontology/contracts/INDEX`,
    `ontology/queries/INDEX`, `ontology/kits/INDEX`: one tab-separated line per
    ClaimType, authored/kit CaptureContract (auto-synthesized snapshot, foreign,
    and pipeline derived contracts live in `sources/INDEX`), QueryDefinition,
    and installed kit; `ontology/contracts/<id>.yaml` names the ClaimTypes that
    admit and require each authored/kit contract. Whether a newer kit release
    exists is not accepted state: `cruxible kit status`.
- `changes/INDEX`: newest-first bounded index of the last 25 accepted
  generations, one tab-separated line each: generation, timestamp, actor,
  human-readable touched refs (`kind/id#field` and definition refs, bounded to
  5 plus `(+k more)`), and rationale. Read this first to see recent changes.
- `changes/<seq>.json`: the accepted change that introduced a current Claim
  or definition revision: its time, actor, the rationale its proposal
  recorded, and the refs it changed.
- `sources/INDEX`: one tab-separated line per evidence source: the source, its
  CaptureContract(s), where it lives (the workspace path the client's source
  catalog binds it to, marked `(missing)` when no such file exists; else a
  Document ref or the external `coordinate/selector` type pairs), how many
  current Claims cite it, and the generation it last changed. Every accepted Document is a
  source, cited or not. The client writes it from `sources/LEDGER` and its own
  catalog after every refresh; the daemon never sees workspace paths.
- `projections/INDEX`: written by the client from its own workspace, never by
  the daemon: one line per workspace file bound to accepted state (a Document
  body, an evidence source, a rendered block), its role, the ref it is bound
  to, and the generation that ref last changed.

The floor shows accepted values, never verdicts: whether a value is still
supported moves with time and evidence, which no coordinate fixes. `get`
answers with the live verdict.

## The loop

1. Read `.cruxible/floor/changes/INDEX` first for recent changes, or
   `grep -rn "some text" .cruxible/floor/current`; for what a field means,
   `grep -rn "<field>:" .cruxible/floor/ontology`.
2. Read the hit's first line: its ref, and the generation it last changed.
3. `cruxible get <ref>` for the live values and verdicts (`orient`
   says how far behind the floor is).
4. Change state with the write verbs (`cruxible set|retire|write`).

An agent without a shell asks `query --contains "some text"` instead. A
Document's body is read with `get Document:<name> --detail body`.

## Retention

Claim values render from their accepted native objects. Prose belongs in
Documents. `sources/LEDGER` records each cited Capture's envelope and retained
body status; missing or damaged evidence is recorded explicitly.

A change's rationale is the one `get` shows: the admission that accepted it,
which never changes; `manifest.json` binds every rationale the changes/ files
show (`notes_digest`).

## Not for grep

- `.cruxible/.ignore` (and `.git/info/exclude`) excludes `floor/` and
  `inspect/` from repo-root `rg --files` scans, while `.cruxible/floor/.ignore`
  lets explicit `rg <pattern> .cruxible/floor` search `*.yaml`, `INDEX`, and
  `README.md` with zero flags, skipping `*.txt` raw sidecars, `checksums.json`,
  and `changes/*.json` (pass `rg --no-ignore` or read a file directly when you
  need them).
- Counts: `ontology/` shows no Subject or Claim counts, which move with every
  write; `orient` has them.
- `sources/LEDGER`: `sources/INDEX` as accepted state alone gives it, with
  only ledger-derived locators (a Document ref, else every external
  `coordinate/selector` type pair, comma-separated, or `-`); the client joins
  workspace paths into `sources/INDEX`.
- `manifest.json` is the compact root header (< 1 KB): it names the accepted
  coordinate, its generation, the renderer, `file_count`, `notes_digest`,
  `checksums_digest` and `floor_digest`. `checksums.json` holds the per-file
  SHA-256 inventory and each file's `changed_at` generation. A refresh fetches
  only the files changed since the floor's own generation.
- Only with `floor export --with-discovery`: `subjects/`, `claim-types/` and
  `procedures/`, the discovery cards other tools read (they carry digests and
  addresses), and `coverage-manifest.json`, the export's coverage boundary.

History, rejected proposals, full evaluation transcripts, Document and evidence
bodies, and authoring-intent exhaust are not exported, so no match here does
not prove absence. The ledger clone is the audit path.
"""


def _render(value: object) -> bytes:
    return pretty_json(json.loads(canonical_bytes(value))).encode("utf-8") + b"\n"


_CLAIM_MEMBER = re.compile(r"claims/[0-9a-f]{2}/(CLM-[0-9a-f]{32})\.json")


def member_ref(path: str) -> str:
    """How a change names one member path: the handle ``get`` resolves."""

    if path.startswith("subjects/") and path.endswith(".json"):
        return path.removeprefix("subjects/").removesuffix(".json")
    if (match := _CLAIM_MEMBER.fullmatch(path)) is not None:
        return match.group(1)
    if path.startswith("documents/") and path.endswith(".json"):
        return "Document:" + path.removeprefix("documents/").removesuffix(".json")
    if path.startswith("claim-types/") and path.endswith(".json"):
        return "ClaimType:" + path.removeprefix("claim-types/").removesuffix(".json").replace(
            "/", "."
        )
    for prefix, kind in _DEFINITION_REFS:
        if path.startswith(prefix) and path.endswith(".json") and "/" not in path[len(prefix) :]:
            return kind + path[len(prefix) : -len(".json")]
    return path


# Definition families named by a flat ``<prefix><name>.json`` path, and the ref ``get`` resolves.
_DEFINITION_REFS = (
    ("subject-kinds/", "SubjectKind:"),
    ("capture-contracts/", "CaptureContract:"),
    ("procedure-mandates/", "ProcedureMandate:"),
    ("lines/", "Line:"),
    ("triggers/", "Trigger:"),
    ("sources/", "Source:"),
    ("query-definitions/", "query:"),
)


def change_rationales(
    instance: PlaybillInstance, generations: Iterable[AcceptedGenerationLocation]
) -> dict[int, tuple[str, ...]]:
    """Each accepted change's rationale: the one ``get`` shows (``ChangeReasons``).

    The exact admission that accepted the change's candidate, by its own
    actor, never withdrawn -- none or several and the change shows none, never
    invented. Admissions are immutable, so a change's rationale is fixed once
    it is accepted: the floor reads it when the change enters and never again.
    """

    generations = list(generations)
    result: dict[int, tuple[str, ...]] = {item.sequence: () for item in generations}
    wanted = [item for item in generations if item.candidate_digest is not None]
    if not wanted:
        return result
    reasons = ChangeReasons(instance)
    reasons.prefetch(wanted)
    for generation in wanted:
        admission = reasons.admission(generation)
        if admission is not None and admission.rationale:
            result[generation.sequence] = (admission.rationale,)
    return result


def change_file(
    generation: AcceptedGenerationLocation,
    *,
    timestamp: str,
    member_paths: Iterable[str],
    rationale: tuple[str, ...],
) -> bytes:
    """``changes/<seq>.json``: one accepted change, its actor, rationale and refs."""

    return _render(
        {
            "sequence": generation.sequence,
            "timestamp": timestamp,
            "actor": generation.actor_id,
            "rationale": list(rationale),
            "changed": sorted({member_ref(path) for path in member_paths}),
        }
    )


def change_path(sequence: int) -> str:
    return f"{CHANGES_PREFIX}{sequence:020d}.json"


def _clean_cell(text: str, *, limit: int | None = None) -> str:
    line = " ".join(text.replace("\t", " ").replace("\r", " ").split("\n", 1)[0].split())
    if limit is not None and len(line) > limit:
        return line[: limit - 3] + "..."
    return line


def _clean_ref_cell(text: str) -> str:
    """Escape only TSV line/column delimiters so locator spacing stays exact."""

    return text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("\t", " ")


def _change_index_definition_ref(path: str) -> str:
    if (
        path.startswith("procedures/")
        and path.endswith(".json")
        and "/" not in path[len("procedures/") :]
    ):
        return "Procedure:" + path[len("procedures/") : -len(".json")]
    if path.startswith("contracts/") and path.endswith(".json"):
        return public_name("Contract:" + path[len("contracts/") : -len(".json")])
    return public_name(member_ref(path))


def change_index_refs(
    member_paths: Iterable[str],
    *,
    claims: Mapping[str, ClaimArtifact],
    notes: Mapping[str, Note],
    max_refs: int = FLOOR_CHANGES_INDEX_MAX_REFS,
) -> str:
    """Human-readable, deduplicated, bounded refs for one ``changes/INDEX`` row.

    Claim paths resolve to ``kind/id#field`` (never opaque 32-hex ``CLM-...``
    hashes); Note paths resolve to ``source#section``; definition paths use
    public names. Bare Subject refs are suppressed when a Claim slot ref for
    that Subject is already listed in the same generation.
    """

    slot_refs: set[str] = set()
    slot_subjects: set[str] = set()
    subject_refs: set[str] = set()
    other_refs: set[str] = set()
    for path in member_paths:
        if _CLAIM_MEMBER.fullmatch(path) is not None:
            claim = claims.get(path)
            if claim is not None:
                subject = claim.statement.subject.artifact_path.removeprefix(
                    "subjects/"
                ).removesuffix(".json")
                slot_subjects.add(subject)
                slot_refs.add(format_slot_ref(subject, claim.statement.predicate))
            else:
                other_refs.add("claim")
        elif path.startswith("subjects/") and path.endswith(".json"):
            subject_refs.add(path.removeprefix("subjects/").removesuffix(".json"))
        elif NOTE_PATH_RE.fullmatch(path) is not None:
            note = notes.get(path)
            if note is not None:
                other_refs.add(f"{note.source_id}#{'/'.join(note.section)}")
            else:
                other_refs.add("note")
        else:
            other_refs.add(_change_index_definition_ref(path))
    refs = sorted(
        slot_refs | (subject_refs - slot_subjects) | other_refs,
        key=lambda item: item.encode("utf-8"),
    )
    if not refs:
        return "-"
    cleaned = [_clean_ref_cell(ref) for ref in refs]
    if len(cleaned) <= max_refs:
        return ", ".join(cleaned)
    return ", ".join(cleaned[:max_refs]) + f" (+{len(cleaned) - max_refs} more)"


def change_index_row(
    generation: AcceptedGenerationLocation,
    *,
    timestamp: str,
    member_paths: Iterable[str],
    rationale: tuple[str, ...],
    claims: Mapping[str, ClaimArtifact],
    notes: Mapping[str, Note],
    max_refs: int = FLOOR_CHANGES_INDEX_MAX_REFS,
) -> str:
    """One tab-separated line of ``changes/INDEX``: gen, timestamp, actor, refs, rationale."""

    actor = _clean_cell(generation.actor_id or "-") or "-"
    refs = change_index_refs(member_paths, claims=claims, notes=notes, max_refs=max_refs)
    reason = (
        _clean_cell(
            "; ".join(item for item in rationale if item),
            limit=_CHANGES_INDEX_RATIONALE_CHARS,
        )
        or "-"
    )
    return "\t".join((f"gen {generation.sequence}", timestamp, actor, refs, reason))


def render_changes_index(
    rows: Mapping[int, str],
    *,
    changed_at: int,
    limit: int = FLOOR_CHANGES_INDEX_LIMIT,
) -> bytes:
    """``changes/INDEX``: newest-first bounded TSV of recent accepted generations."""

    ordered = sorted(rows, reverse=True)[:limit]
    header = (
        f"# changes INDEX  {len(ordered)} recent changes  "
        f"columns: gen, timestamp, actor, refs, rationale  changed gen {changed_at}"
    )
    lines = (header, *(rows[sequence] for sequence in ordered))
    return "".join(f"{line}\n" for line in lines).encode("utf-8")


def render_change_artifacts(
    instance: PlaybillInstance,
    history: HistoryReader,
    *,
    json_rationales: Mapping[int, tuple[str, ...]],
    index_rationales: Mapping[int, tuple[str, ...]],
    claims: Mapping[str, ClaimArtifact],
    notes: Mapping[str, Note],
) -> tuple[dict[int, bytes], dict[int, str]]:
    """Render requested ``changes/<seq>.json`` files and ``changes/INDEX`` rows in one pass.

    Members come from the history index, timestamps from accepted commit headers,
    and Claim/Note refs from the floor index's already-parsed artifacts (falling
    back to a targeted blob lookup only when a path is absent from the target tree).
    """

    wanted = sorted({*json_rationales, *index_rationales})
    if not wanted:
        return {}, {}
    generations = {sequence: history.generation(sequence) for sequence in wanted}
    members = history.member_paths_by_sequence(wanted)
    timestamps = {
        sequence: instance._ledger.commit_timestamps(generation.git_oid)[0].strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        for sequence, generation in generations.items()
    }
    files: dict[int, bytes] = {}
    for sequence in sorted(json_rationales):
        generation = generations[sequence]
        files[sequence] = change_file(
            generation,
            timestamp=timestamps[sequence],
            member_paths=members.get(sequence, ()),
            rationale=json_rationales[sequence],
        )
    rows: dict[int, str] = {}
    for sequence in sorted(index_rationales):
        generation = generations[sequence]
        paths = members.get(sequence, ())
        missing_claims = [
            path
            for path in paths
            if _CLAIM_MEMBER.fullmatch(path) is not None and path not in claims
        ]
        missing_notes = [
            path for path in paths if NOTE_PATH_RE.fullmatch(path) is not None and path not in notes
        ]
        row_claims: Mapping[str, ClaimArtifact] = claims
        row_notes: Mapping[str, Note] = notes
        if missing_claims or missing_notes:
            blobs = instance.blobs_at(generation.git_oid, [*missing_claims, *missing_notes])
            if missing_claims:
                extra_claims = {
                    path: parse_claim(content, path=path)
                    for path in missing_claims
                    if (content := blobs.get(path)) is not None
                }
                if extra_claims:
                    row_claims = ChainMap(extra_claims, claims)  # type: ignore[arg-type]
            if missing_notes:
                extra_notes = {
                    path: parse_note(content, path=path)
                    for path in missing_notes
                    if (content := blobs.get(path)) is not None
                }
                if extra_notes:
                    row_notes = ChainMap(extra_notes, notes)  # type: ignore[arg-type]
        rows[sequence] = change_index_row(
            generation,
            timestamp=timestamps[sequence],
            member_paths=paths,
            rationale=index_rationales[sequence],
            claims=row_claims,
            notes=row_notes,
        )
    return files, rows


def render_changes(
    instance: PlaybillInstance,
    history: HistoryReader,
    rationales: Mapping[int, tuple[str, ...]],
) -> dict[int, bytes]:
    """Render the change file of each sequence in ``rationales``, with its rationale.

    The members come from the history index and the time from the accepted
    commit (the ledger stamps it from the candidate's own timestamp), so no
    change-set record is re-read.
    """

    files, _rows = render_change_artifacts(
        instance,
        history,
        json_rationales=rationales,
        index_rationales={},
        claims={},
        notes={},
    )
    return files
