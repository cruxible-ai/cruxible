"""One text rendering per result, shared by the CLI and the SDK objects' ``str()``.

The same request gives the same text on every surface: ``cruxible orient``
prints ``render_orient``, and ``print(cx.orient())`` shows it too; a write
outcome, an authoring landing and an accepted coordinate render here once.
``repr()`` stays the full model. Each renderer reads only the result it is
given: no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

from cruxible_client._error_base import printable
from cruxible_client.contracts._repr import one_line_repr as one_line_repr
from cruxible_client.contracts.claim_type_inputs import CLAIM_TYPE_LINT_TEXT
from cruxible_client.contracts.get_display import get_value_display
from cruxible_client.contracts.get_text import based_on_text, file_shown
from cruxible_client.contracts.public_names import public_name as _public_name

if TYPE_CHECKING:
    from cruxible_client.contracts import (
        NextHealth,
        NextItem,
        NextRepair,
        NextRepairRequirement,
        NextStatus,
    )
    from cruxible_client.contracts.authoring_landing import (
        AuthoringLanded,
        AuthoringProposed,
        AuthoringRefused,
    )
    from cruxible_client.contracts.proposal_summary import (
        ProposalReviewSummary,
        ReviewChange,
        ReviewDefinition,
    )
    from cruxible_client.contracts.vocabulary_file import (
        VocabularyApplyResult,
        VocabularyExportResult,
        VocabularyPlan,
    )
    from cruxible_client.contracts.write import ApprovalNeeded, ChangeOutcome, WriteOutcome

#: How many hex digits of a Git OID name a generation in text, as ``World`` prints it.
SHORT_OID = 12


def short_oid(git_oid: str) -> str:
    """A Git OID as text shows it: its first ``SHORT_OID`` hex digits."""

    return git_oid[:SHORT_OID]


def short_provider_build(name: str) -> str:
    """A provider build as text shows it: ``NAME/<64 hex>`` (or ``Provider:NAME/...``)
    as ``NAME/<12 hex>``, as coordinates show a Git OID."""

    bare = name.removeprefix("Provider:")
    head, separator, build = bare.rpartition("/")
    if not separator or len(build) <= SHORT_OID:
        return bare
    return f"{head}/{build[:SHORT_OID]}"


# -- orient --------------------------------------------------------------------


def _orient_predicate_line(item: Mapping[str, Any]) -> str:
    kind = item["type"]
    if item.get("members"):
        prefix = "ordered_enum[" if str(kind).startswith("ordered_enum") else "enum["
        kind = prefix + "|".join(str(member) for member in item["members"]) + "]"
    parts = [str(item["name"]), str(item["cardinality"]), kind]
    if item.get("live_claims") is not None:
        parts.append(f"claims={item['live_claims']}")
    if item.get("subjects_with_value") is not None:
        parts.append(f"subjects={item['subjects_with_value']}")
    if item.get("stale_after"):
        parts.append(f"stale_after={item['stale_after']}")
    if item.get("evidence") is not None:
        parts.append("evidence=" + (",".join(map(_public_name, item["evidence"])) or "(none)"))
    return "  ".join(parts)


#: A query's description in the default map: its first sentence, at most this long.
_ORIENT_QUERY_TEXT_LIMIT = 100

#: Under a field's first sentence: where its whole description is read.
_ORIENT_DESCRIPTION_HINT = "(field text: first sentence; whole: cruxible get ClaimType:<predicate>)"


def _orient_kind_summary(kind: Mapping[str, Any]) -> str:
    """One line per kind in the default map (`OrientKindSummary`): its first
    fields by name and a count of the rest; `orient --kind` prints every field."""

    names = [str(name) for name in kind.get("fields", ())]
    more = int(kind.get("more_fields", 0))
    fields = f"  fields={','.join(names)}" + (f" (+{more})" if more > 0 else "") if names else ""
    return f"{kind['kind']}  subjects={kind['subjects']}{fields}"


def _flattened_counts(counts: Mapping[str, Any], prefix: str = "") -> list[str]:
    """Non-zero counts as `name=N`, a nested family as `family.name=N`."""

    flat: list[str] = []
    for name, value in counts.items():
        if isinstance(value, Mapping):
            flat.extend(_flattened_counts(value, f"{prefix}{name}."))
        elif value:
            flat.append(f"{prefix}{name}={value}")
    return flat


def _first_sentence(text: str) -> str:
    """A description's first sentence, cut to the default map's width."""

    first = text.strip().split("\n", 1)[0]
    end = first.find(". ")
    if end != -1:
        first = first[: end + 1]
    if len(first) > _ORIENT_QUERY_TEXT_LIMIT:
        first = first[: _ORIENT_QUERY_TEXT_LIMIT - 3].rstrip() + "..."
    return first


def render_orient(result: Mapping[str, Any]) -> str:
    """An orient result (its JSON form) as the lines the CLI prints and ``str()`` shows."""

    lines = [
        f"Cruxible {result['instance']} generation={result['generation']} "
        f"at {result['coordinate']['git_oid'][:12]} proposed {result['proposed_at']}"
    ]
    if result.get("mirror_url"):
        lines.append(f"Ledger mirror: {result['mirror_url']}")
    floor = result.get("floor")
    if floor is not None:
        behind = floor["generations_behind"]
        lines.append(
            f"Floor: .cruxible/floor at {floor['at'][:12]}, "
            + (
                "current"
                if behind == 0
                else "generations behind unknown"
                if behind is None
                else f"{behind} generation(s) behind"
            )
            + ("" if behind == 0 else "; refresh: cruxible floor export --force")
        )
        lines.append(
            "  Floor map: changes/INDEX, ontology/{INDEX,lines/,procedures/,mandates/}, "
            "current/<kind>/INDEX  (rg <term> .cruxible/floor)"
        )
    files = result.get("workspace_files")
    if files is not None:
        more = files["total"] - len(files["paths"])
        lines.append(
            f"Files ({files['total']}): "
            + ", ".join(files["paths"])
            + (f", +{more} more" if more > 0 else "")
            + "; read one: cruxible section FILE#Heading"
        )
    vocabulary = result.get("vocabulary_file")
    if vocabulary is not None:
        at = vocabulary.get("at")
        state = vocabulary["state"]
        lines.append(
            "Vocabulary file: .cruxible/vocabulary.yaml"
            + ("" if at is None else f" at {at[:12]}")
            + ", "
            + (
                "current"
                if state == "current"
                else f"behind by {vocabulary.get('definitions_behind', 0)} definition(s)"
                if state == "behind"
                else "baseline invalid"
            )
            + (
                ""
                if state == "current"
                else "; refresh: cruxible vocabulary export"
                if state == "behind"
                else "; restore its header, or replace it: cruxible vocabulary export --force"
            )
        )
    you = result.get("you")
    if you is not None:
        refusal = you.get("authoring_refusal") or {}
        verdict = (
            "can author"
            if you["can_author"]
            else f"cannot author ({refusal.get('code')}): {refusal.get('detail')}"
        )
        lines.append(f"You: {you['actor'] or '(no actor)'}, {verdict}")
    kinds = result.get("kinds")
    if kinds is not None:
        lines.append(f"Kinds ({len(kinds)}):")
        empty = [str(kind["kind"]) for kind in kinds if not kind["subjects"]]
        for kind in kinds:
            if kind["subjects"]:
                lines.append(f"  {_orient_kind_summary(kind)}")
        if empty:
            lines.append(f"  no subjects yet ({len(empty)}): {', '.join(empty)}")
    artifacts = result.get("artifacts")
    if artifacts is not None:
        counts = _flattened_counts(artifacts)
        lines.append("Artifacts: " + (" ".join(counts) if counts else "none"))
    detail = result.get("kind_detail")
    if detail is not None:
        shared = detail.get("evidence")
        lines.append(
            f"Kind {detail['kind']}  subjects={detail['subjects']}"
            + (f"  evidence={','.join(map(_public_name, shared))}" if shared else "")
        )
        for item in detail["predicates"]:
            lines.append(f"  {_orient_predicate_line(item)}")
            if item.get("description"):
                lines.append(f"    {_first_sentence(item['description'])}")
        if any(item.get("description") for item in detail["predicates"]):
            lines.append(_ORIENT_DESCRIPTION_HINT)
        if detail.get("incoming"):
            lines.append("Incoming (--follow-in): " + ", ".join(detail["incoming"]))
        if detail["sample_subject_ids"]:
            lines.append("Sample subjects: " + ", ".join(detail["sample_subject_ids"]))
    section = result.get("section")
    # "running" filters the runs page. Both variants carry the same wire field.
    rows_key = "runs" if section == "running" else section
    if section == "graph":
        graph = result["graph"]
        lines.append(
            f"Graph: subjects={graph['totals']['subjects']}  "
            f"this page: nodes={len(graph['nodes'])} edges={len(graph['edges'])}"
        )
        lines.extend(f"  {node['subject']}" for node in graph["nodes"])
        for edge in graph["edges"]:
            qualifier = f"[{edge['qualifier']}]" if edge.get("qualifier") else ""
            lines.append(
                f"  {edge['source']} -{edge['predicate']}{qualifier}-> {edge['target']}  "
                f"{edge['claim']}"
            )
    elif rows_key is not None and not result[rows_key]:
        label = "runs in progress" if section == "running" else rows_key.replace("_", " ")
        lines.append(f"(no {label})")
    if section == "principals":
        for row in result["principals"]:
            lines.append(
                f"Principal:{row['principal_id']}  {row['kind']}  {row['status']}  "
                f"{row['algorithm']}"
            )
    if section == "policies":
        for row in result["policies"]:
            lines.append(
                f"{row['declaring_artifact_identity']}  {row['policy_kind']}  "
                f"{row['placement']}  {row['field_path']}"
            )
    if section == "runbooks":
        for row in result["runbooks"]:
            latest = row.get("last_run") or "none"
            if row.get("last_run_at"):
                latest += f" at {row['last_run_at']}"
            lines.append(
                f"{row['runbook']}  {row['lifecycle']}  steps={row['steps']}  "
                f"triggers={row['triggers_total']}  last run={latest}"
            )
            if row.get("description"):
                lines.append(f"  {_first_sentence(row['description'])}")
    if section == "lines" and result["lines"]:
        # Fixed columns under a header: optional fields read "-", never shift cells.
        lines.append("LINE  LIFECYCLE  PROCEDURE  AUTHORITY  TRIGGER  ENABLEMENT  DUE  WAITING")
        for row in result["lines"]:
            enablement = row.get("enablement") or (
                "not enabled" if row.get("triggers_inactive") else "-"
            )
            lines.append(
                f"{row['line']}  {row['lifecycle']}  {row['procedure']}  {row['authority']}  "
                f"{row['trigger']}  {enablement}  {row.get('due', 0)}  {row.get('waiting', 0)}"
            )
    if rows_key in {
        "documents",
        "procedures",
        "runs",
        "captures",
        "capture_contracts",
        "predictions",
    }:
        for row in result[rows_key]:
            # Cells read stored names (a contract, a source) by their public names.
            lines.append(
                "  ".join(
                    _public_name(value) if isinstance(value, str) else str(value)
                    for value in row.values()
                )
            )
    if section == "sources":
        for row in result["sources"]:
            latest = row["latest"]
            state = (
                "  (unavailable)"
                if latest.get("unavailable")
                else "  (erased)"
                if latest.get("erased")
                else "  (unavailable)"
                if latest.get("status") == "unavailable"
                else ""
            )
            contracts_line = ", ".join(
                _public_name(item["contract"])
                + (f" v{item['version']}" if item.get("version") else "")
                + f" ({item['landings']})"
                for item in row["contracts"]
            )
            lines.append(
                f"{row['logical_source']}  landings={row['landings']}  "
                f"last landed {latest['landed_at']} {latest.get('capture') or '-'}{state}  "
                f"by {latest.get('line') or latest['run']}  under {contracts_line}"
            )
        if result.get("sources_unattributed"):
            lines.append(
                f"({result['sources_unattributed']} landings whose record or Capture can no "
                "longer be read are attributed to no source)"
            )
    if section == "pins":
        for row in result["pins"]:
            stale = "" if row.get("current", True) else "  (not the current version)"
            lines.append(f"{row['source']}  -{row['role']}->  {row['target']}{stale}")
    if section == "mandates":
        for row in result["mandates"]:
            lines.append(
                f"{row['mandate']}  {row['line']}  {row['grants']}  {row['state']}  "
                f"expires {row['expires_at']}" + ("  suspended" if row.get("suspended") else "")
            )
            for scope in row.get("scope", ()):
                changes = ",".join(
                    f"{kind}[{'|'.join(change['basis'])}]"
                    for kind, change in scope["changes"].items()
                )
                lines.append(f"  settles {scope['claim_type']}  {changes}  binds {scope['binds']}")
            if row.get("condition_query"):
                lines.append(f"  condition {row['condition_query']}")
            if row.get("subject_creation"):
                lines.append(f"  may create {', '.join(row['subject_creation'])}")
    if section == "operations":
        for row in result["operations"]:
            build = str(row["build"]).removeprefix("Provider:")
            lines.append(
                f"{build}#{row['operation']}  {row['input']} -> {row['output']}  ({row['effect']})"
            )
            if row.get("refusals"):
                lines.append(f"  refuses {', '.join(row['refusals'])}")
    if section == "generations":
        for row in result["generations"]:
            approvals = ",".join(row.get("approvals", ())) or "-"
            lines.append(
                f"seq {row['sequence']} at {row['git_oid'][:12]}  proposed {row['proposed_at']}  "
                f"by {row.get('proposer') or '-'}  approved {approvals}  "
                f"members={row['members']}"
                + (f"  {row['proposal']}" if row.get("proposal") else "")
            )
            if row.get("because"):
                lines.append(f"  because: {printable(row['because'])}")
    if section == "activity":
        for row in result["activity"]:
            # One line per event: when, what, what it opens, then its own fields.
            fields = (
                f"{key}={','.join(value) if isinstance(value, list) else printable(str(value))}"
                for key, value in row.items()
                if key not in {"at", "event", "ref", "because"}
            )
            lines.append(
                "  ".join((row["at"], row["event"], row.get("ref") or "-", *fields)).rstrip()
            )
            if row.get("because"):
                lines.append(f"  because: {printable(row['because'])}")
    if section == "contracts":
        for row in result["contracts"]:
            pins = row.get("pins", ())
            lines.append(
                f"{row['contract']}  fields={row['fields']}"
                + (f"  pins={','.join(pins)}" if pins else "")
            )
            if row.get("description"):
                lines.append(f"  {row['description']}")
    if section == "capabilities":
        for row in result["capabilities"]:
            lines.append(f"{row['capability']}  {row['effect']}  {row['in']} -> {row['out']}")
            lines.append(f"  {row['description']}")
    if section == "subject_kinds":
        for row in result["subject_kinds"]:
            rule = (
                "minted"
                if row["rule"] == "minted"
                else f"keys: {', '.join(row.get('keys', ()))} ({row.get('uniqueness')})"
            )
            lines.append(
                f"{row['kind']}  {rule}" + (f"  kit={row['kit']}" if row.get("kit") else "")
            )
    if section == "claim_types":
        for row in result["claim_types"]:
            lines.append(
                f"{row['predicate']}  kinds={','.join(row['subject_kinds'])}  "
                + _orient_predicate_line(row).split("  ", 1)[1]
                + (f"  kit={row['kit']}" if row.get("kit") else "")
            )
            if row.get("description"):
                lines.append(f"  {_first_sentence(row['description'])}")
        if any(row.get("description") for row in result["claim_types"]):
            lines.append(_ORIENT_DESCRIPTION_HINT)
    queries = result.get("queries")
    if queries:
        if section is None:
            lines.append("Queries:")
        for query in queries:
            params = ", ".join(query["params"])
            description = query.get("description") or ""
            if section is None:
                description = _first_sentence(description)
            lines.append(
                f"  {query['name']}({params})" + (f"  {description}" if description else "")
            )
    attention = result.get("attention")
    if result.get("attention_scope") == "head_only":
        lines.append("attention: head only")
    if attention is not None:
        setup = attention.get("setup_items")
        lines.append(
            f"Attention: next={attention['next_items']} "
            + (f"setup={setup} " if setup else "")
            + f"open_proposals={attention['open_proposals']}"
            # psw F4: next=0 read as an empty queue over 18 drift rows.
            + " (workspace rows not counted: next)"
        )
        lines.extend(f"  {line}" for line in attention["top"])
        lines.extend(f"  note: {line}" for line in attention.get("notes", ()))
        vocabulary_file = result.get("vocabulary_file")
        if vocabulary_file is not None and vocabulary_file["state"] != "current":
            # next= counts accepted state; the workspace's own rows are next's.
            lines.append(
                "  note: next= counts accepted state; the vocabulary file row is in `cruxible next`"
            )
        enablements = attention.get("enablements")
        if enablements is not None:
            lines.append(
                f"  Line enablements: running={enablements['running']} "
                f"stalled={enablements['stalled']} stopped={enablements['stopped']}"
            )
            lines.extend(f"    {line}" for line in enablements.get("needs_attention", ()))
    if result.get("next"):
        lines.append("Next:")
        lines.extend(f"  {line}" for line in result["next"])
    return "\n".join(lines)


# -- write outcomes ------------------------------------------------------------


def _value_text(value: object) -> str:
    return get_value_display(value).text


def awaiting_text(approval: ApprovalNeeded) -> str:
    """What the write waits for, worded by why it stopped (never naming the caller as approver).

    Only an independent approval has approvers; a write stopped by its caller's
    tier or by ``accept=never`` waits on an activation, which ``next`` names.
    """

    if approval.reason == "activation_not_permitted":
        return "activation; your tier cannot activate"
    if approval.reason == "accept_never":
        return "kept (accept=never)"
    if not approval.eligible_approvers:
        return (
            "independent approval; no eligible approver; add one: "
            "cruxible principal add PRINCIPAL_ID --key-dir DIR"
        )
    return f"independent approval; approvers: {', '.join(approval.eligible_approvers)}"


#: Accepted writes with more changes than this omit per-change value prose in text display.
_LARGE_ACCEPTED_WRITE_CHANGES = 10


def _compact_change_outcome_line(
    change: ChangeOutcome,
    *,
    extra: Sequence[str] = (),
    file_paths: Mapping[str, str] | None = None,
) -> str:
    """Concise change line for large accepted bulk writes, omitting verbose value prose."""

    target = " ".join(part for part in (change.subject, change.field or change.predicate) if part)
    if change.op == "create":
        line = f"create {change.subject or '(id assigned on submit)'}: {change.resolved}"
    elif change.op == "retire" and change.field is None:
        line = f"retire Subject {change.subject}"
    elif change.op == "about":
        file = "-" if change.file is None else file_shown(change.file, file_paths)
        where = f"{file}#{'/'.join(change.section or ())}"
        about = (
            "(id assigned on submit)"
            if change.about is None
            else ", ".join(change.about) or "(unlinked: retired)"
        )
        line = f"note {where} about {about} [{change.note}]"
    elif change.op in ("retire", "add", "rebind", "repin"):
        shown_target = (
            " ".join(part for part in (change.subject, change.field or change.predicate) if part)
            if change.op == "repin"
            else target
        )
        line = f"{change.op} {shown_target}"
    elif change.before is not None and change.before == change.after and not change.already_live:
        line = f"reobserve {target}"
    else:
        line = f"set {target}"
    details = [item for item in (change.claim,) if item]
    if change.already_live:
        details.append("already live")
    if change.verdict is not None and change.verdict != "supported":
        details.append(f"verdict {change.verdict}")
    if change.retired:
        details.append(f"also retires {', '.join(change.retired)}")
    if change.contenders_created:
        details.append(f"contends with {', '.join(change.contenders_created)}")
    details.extend(extra)
    return line + (f" [{'; '.join(details)}]" if details else "")


def change_outcome_line(
    change: ChangeOutcome,
    *,
    extra: Sequence[str] = (),
    file_paths: Mapping[str, str] | None = None,
    compact: bool = False,
) -> str:
    """One change as a write outcome (and a proposal review) prints it, unindented.

    ``extra`` are further bracketed details, after the outcome's own. A note's
    file reads as its workspace path when ``file_paths`` maps it (``file_shown``).
    When ``compact`` is True (large accepted bulk writes), ``before``/``after``
    value prose and default metadata are omitted.
    """

    if compact:
        return _compact_change_outcome_line(change, extra=extra, file_paths=file_paths)
    target = " ".join(part for part in (change.subject, change.field) if part)
    if change.op == "create":
        line = f"create {change.subject or '(id assigned on submit)'}: {change.resolved}"
    elif change.op == "retire" and change.field is None:
        line = f"retire Subject {change.subject}"
    elif change.op == "retire":
        line = f"retire {target}: {_value_text(change.before)}"
    elif change.op == "add":
        line = f"add {target}: {_value_text(change.after)}"
    elif change.op == "rebind":
        line = f"rebind {target}: {_value_text(change.after)} (value unchanged)"
    elif change.op == "repin":
        repin_target = " ".join(
            part for part in (change.subject, change.field or change.predicate) if part
        )
        if change.before is None and change.after is None:
            line = f"repin {repin_target} (pins refreshed)"
        else:
            line = f"repin {repin_target}: {_value_text(change.after)} (value unchanged)"
    elif change.op == "about":
        file = "-" if change.file is None else file_shown(change.file, file_paths)
        where = f"{file}#{'/'.join(change.section or ())}"
        about = (
            "(id assigned on submit)"
            if change.about is None
            else ", ".join(change.about) or "(unlinked: retired)"
        )
        line = f"note {where} about {about}  [{change.note}]"
    elif change.before is None:
        line = f"set {target}: {_value_text(change.after)}"
    elif change.before == change.after and not change.already_live:
        # The same value on new evidence: history calls this revision reobserved.
        line = f"reobserve {target}: {_value_text(change.after)} (value unchanged)"
    else:
        line = f"set {target}: {_value_text(change.before)} -> {_value_text(change.after)}"
    details = [item for item in (change.claim,) if item]
    if change.already_live:
        details.append("already live")
    if change.verdict is not None:
        details.append(f"verdict {change.verdict}")
    if change.capture is not None:
        details.append(f"evidence {change.capture}")
    if change.retired:
        details.append(f"also retires {', '.join(change.retired)}")
    if change.contenders_created:
        details.append(f"contends with {', '.join(change.contenders_created)}")
    if change.role is not None:
        details.append(f"role {change.role}")
    if change.based_on:
        details.append(f"based on {', '.join(change.based_on)}")
    details.extend(extra)
    return line + (f"  [{'; '.join(details)}]" if details else "")


def write_outcome_lines(
    outcome: WriteOutcome, *, file_paths: Mapping[str, str] | None = None
) -> list[tuple[str, bool]]:
    """A write outcome's lines, each with whether the CLI prints it to stderr.

    A file reads as its workspace path: ``file_paths`` (by default the catalog
    the workspace write read, ``WriteOutcome.file_paths``) maps a catalog name
    to it; the name is shown only where nothing maps it.
    """

    if file_paths is None:
        file_paths = outcome.file_paths
    lines: list[tuple[str, bool]] = []

    def out(text: str, *, err: bool = False) -> None:
        lines.append((text, err))

    head = outcome.status.replace("_", " ")
    out(f"{head} (generation {outcome.coordinate.generation}, {outcome.coordinate.git_oid})")
    if outcome.hint is not None:
        out(outcome.hint)
    for doc in outcome.docs:
        out(
            f"  doc {doc.file or file_shown(doc.source_id or '-', file_paths)} "
            f"{list(doc.section)}: "
            f"{'written' if doc.written else 'not written'} ({doc.after_digest})"
        )
        if doc.refusal:
            out(f"{doc.refusal.code}: {doc.refusal.message}. {doc.refusal.repair}", err=True)
    for item in outcome.catalogued:
        done = "catalogued" if item.written else "would catalogue"
        out(f"  {done} {item.file} (as {item.name})")
    compact_changes = (
        outcome.status == "accepted" and len(outcome.changes) > _LARGE_ACCEPTED_WRITE_CHANGES
    )
    for change in outcome.changes:
        out(f"  {change_outcome_line(change, file_paths=file_paths, compact=compact_changes)}")
    for subject in outcome.subjects_added:
        out(f"  + subject {subject}")
    if outcome.blast_radius is not None:
        from cruxible_client.contracts.get_text import blast_radius_lines

        for line in blast_radius_lines(outcome.blast_radius):
            out(line)
    if outcome.proposal is not None and outcome.status != "accepted":
        out(f"proposal: {outcome.proposal.proposal_id} ({outcome.proposal.state})")
    if outcome.approval is not None:
        out(f"awaiting: {awaiting_text(outcome.approval)}")
    from cruxible_client.contracts.write import MAX_RETAINED_CITATION_WARNINGS

    retained_shown = 0
    retained_omitted = outcome.retained_citations_omitted or 0
    for warning in outcome.warnings:
        if warning.code == "cruxible.write.citations_retained":
            if retained_shown >= MAX_RETAINED_CITATION_WARNINGS:
                retained_omitted += 1
                continue
            retained_shown += 1
        out(f"warning {warning.code}: {warning.message}", err=True)
    if retained_omitted > 0:
        out(
            f"warning cruxible.write.citations_retained: "
            f"... and {retained_omitted} more retained citations",
            err=True,
        )
    if outcome.refusal is not None:
        refusal = outcome.refusal
        where = "" if refusal.change is None else f" (change {refusal.change})"
        out(f"{refusal.code}{where}: {refusal.message}", err=True)
        if refusal.candidates:
            out(f"  nearest: {', '.join(refusal.candidates)}", err=True)
        if refusal.repair:
            out(f"  repair: {refusal.repair}", err=True)
    if outcome.next is not None:
        out(f"next: {outcome.next}")
    return lines


def render_write_outcome(outcome: WriteOutcome) -> str:
    """A write outcome as the CLI prints it, stdout and stderr lines in order."""

    return "\n".join(text for text, _err in write_outcome_lines(outcome))


# -- proposal reviews ----------------------------------------------------------


def _json_text(value: object) -> str:
    import json

    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _plain(value: object) -> str:
    """A stored value in a text cell: a string as written, anything else as compact JSON."""

    return printable(value) if isinstance(value, str) else printable(_json_text(value))


def _summary_value_text(value: object) -> str:
    """A bounded review value (``ReviewSummaryValue``) as one cell."""

    if value is None:
        return "-"
    text = _plain(getattr(value, "value", None))
    return text + ("..." if getattr(value, "truncated", False) else "")


def _instant(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _table(rows: Sequence[Sequence[str]], indent: str) -> list[str]:
    """Rows as left-aligned columns, two spaces apart."""

    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    return [
        (indent + "  ".join(cell.ljust(width) for cell, width in zip(row, widths))).rstrip()
        for row in rows
    ]


def review_change_lines(
    item: ReviewChange,
    *,
    why: str | None = None,
    file_paths: Mapping[str, str] | None = None,
    citations_by_id: Mapping[str, Any] | None = None,
    cited_texts: Mapping[str, str] | None = None,
) -> list[str]:
    """One proposed value change: the write outcome's line, what it cites, and why.

    Cited text that is exactly ``why`` (the proposal's own rationale, already
    printed) is named, not repeated. A cited file reads as its workspace path
    when ``file_paths`` maps its catalog name (``file_shown``).
    """

    # The role a value is stated in is part of what a reviewer approves, the
    # common normative role included; the outcome's own role is not repeated.
    shown_role = item.role is not None and item.change.op not in ("create", "retire")
    extra = [f"role {item.role}"] if shown_role and item.change.role is None else []
    change = item.change.model_copy(update={"based_on": ()}) if item.based_on else item.change
    lines = [f"  {change_outcome_line(change, extra=extra, file_paths=file_paths)}"]
    change_citations = (
        tuple(citations_by_id[ref] for ref in item.citation_refs if ref in citations_by_id)
        + item.citations
        if item.citation_refs and citations_by_id
        else item.citations
    )
    for citation in change_citations:
        if (
            cited_texts
            and citation.text is None
            and citation.text_ref is not None
            and citation.text_ref in cited_texts
        ):
            citation = citation.model_copy(
                update={"text": cited_texts[citation.text_ref], "text_ref": None}
            )
        where = file_shown(citation.source, file_paths, public=True) if citation.source else "-"
        if citation.section:
            where += "#" + "/".join(citation.section)
        elif citation.anchor:
            where += "#" + citation.anchor
        kind, _, qualifier = citation.origin.partition(":")
        origin = " (own words)" if kind == "self_source" else ""
        if qualifier == "proposer_asserted":
            origin += " (proposer-asserted file origin, unverified by daemon)"
        lines.append(f"    cites {citation.capture} {printable(where)}{origin}")
        if citation.erased is not None:
            erased = citation.erased
            lines.append(
                f"      erased by {printable(erased.by)} at {_instant(erased.at)}: "
                f"{printable(erased.because)}"
            )
        elif citation.unavailable:
            lines.append("      unavailable: the cited body is missing or damaged here")
        elif citation.text_withheld:
            lines.append("      (cited text withheld: needs body read)")
        elif citation.text is not None and why is not None and citation.text == why.strip():
            lines[-1] += ": the Why text above"
        elif citation.text is not None:
            text_lines = [line for line in citation.text.splitlines() if line.strip()]
            if citation.text_truncated:
                text_lines[-1:] = [(text_lines[-1] if text_lines else "") + " ..."]
            lines.extend(f"      | {printable(line)}" for line in text_lines)
    if item.citations_more:
        lines.append(f"    cites {item.citations_more} more")
    for pin in item.based_on:
        lines.append(f"    based on {based_on_text(pin.claim, pin.subject, pin.field)}")
    if item.rationale:
        lines.append(f"    because: {printable(item.rationale)}")
    return lines


def _first_citation_contract(item: Any) -> bool:
    """A workspace file's own CaptureContract that a first citation of the file creates."""

    from cruxible_client.contracts.captures import FOREIGN_SOURCE_CONTRACT_PREFIX

    return (
        getattr(item, "kind", None) == "CaptureContract"
        and getattr(item, "action", None) == "created"
        and str(getattr(item, "name", "")).startswith(FOREIGN_SOURCE_CONTRACT_PREFIX)
    )


def review_definition_lines(
    item: ReviewDefinition, *, file_paths: Mapping[str, str] | None = None
) -> list[str]:
    """One proposed definition: a heading, then its typed fields as terse rows.

    ``file_paths`` (the caller's workspace catalog) names a note's file by its path.
    """

    from cruxible_client.contracts.mandate_scope import MANDATE_CHANGE_KIND_ORDER
    from cruxible_client.contracts.proposal_summary import (
        ReviewClaimTypeDefinition,
        ReviewDocumentDefinition,
        ReviewLineDefinition,
        ReviewMandateDefinition,
        ReviewNoteDefinition,
        ReviewProcedureDefinition,
        ReviewProviderDefinition,
        ReviewRunbookDefinition,
        ReviewSourceDefinition,
        ReviewTriggerDefinition,
    )

    # Names read in their public spelling (`playbill.` -> `cruxible.`); JSON keeps them.
    # A provider build reads as ``NAME/<12 hex>``; its ``build`` row has the whole key.
    name = short_provider_build(item.name) if item.kind == "Provider" else item.name
    lines = [f"  {item.kind} {_public_name(name)}: {item.action}"]
    rows: list[tuple[str, str]] = []
    detail = item.detail
    if isinstance(detail, ReviewLineDefinition):
        rows.append(("procedure", detail.procedure))
        rows.append(("authority", detail.authority))
        for binding in detail.bindings:
            rows.append(("binding", f"{binding.slot} -> {binding.provider}#{binding.operation}"))
            for secret_slot, secret_ref in binding.secrets.items():
                rows.append(("secret", f"{binding.slot}.{secret_slot} -> {secret_ref}"))
        rows.extend(
            ("parameter", f"{name} = {_summary_value_text(value)}")
            for name, value in detail.parameters.items()
        )
        rows.extend(
            ("acquisition", f"{output}: {', '.join(origins) or '(no origins)'}")
            for output, origins in detail.acquisition.items()
        )
        if detail.budgets:
            rows.append(
                ("budget", "  ".join(f"{name}={value}" for name, value in detail.budgets.items()))
            )
        if detail.inbox:
            rows.append(("inbox", ", ".join(detail.inbox)))
        if detail.trigger_input:
            rows.append(("trigger input", detail.trigger_input))
    elif isinstance(detail, ReviewProcedureDefinition):
        if detail.description:
            lines.append(f"    {printable(detail.description)}")
        rows.append(("authority", detail.authority))
        for slot in detail.slots:
            rows.append(("slot", slot))
        for emission in detail.emissions:
            parts = [f"create={emission.create}"]
            if emission.keys:
                parts.append("keys=" + ",".join(emission.keys))
            if emission.fields:
                parts.append("fields=" + ",".join(emission.fields))
            if emission.evidence_captures:
                grade = f" [{emission.evidence_grade}]" if emission.evidence_grade else ""
                parts.append("evidence=" + ",".join(emission.evidence_captures) + grade)
            elif emission.evidence_grade:
                parts.append(f"grade={emission.evidence_grade}")
            rows.append(("emit", f"{emission.subject_kind} ({'; '.join(parts)})"))
    elif isinstance(detail, ReviewMandateDefinition):
        rows.append(("line", detail.line))
        rows.append(("grants", detail.grants))
        rows.append(("valid", f"{_instant(detail.valid_from)} .. {_instant(detail.expires_at)}"))
        if detail.namespace:
            rows.append(("namespace", ", ".join(detail.namespace)))
        if detail.subjects:
            rows.append(("subjects", detail.subjects))
        if detail.condition:
            rows.append(("condition", _public_name(detail.condition)))
        if detail.subject_creation:
            rows.append(("may create", ", ".join(detail.subject_creation)))
        if detail.suspended:
            rows.append(("suspended", "yes"))
        if detail.carry:
            rows.append(("carry", detail.carry))
    elif isinstance(detail, ReviewRunbookDefinition):
        if detail.description:
            lines.append(f"    {printable(detail.description)}")
        rows.extend(
            (str(index), _public_name(step)) for index, step in enumerate(detail.steps, start=1)
        )
    elif isinstance(detail, ReviewSourceDefinition):
        rows.append(("class", f"{detail.source_class} ({detail.observation})"))
        rows.append(("locator", detail.locator))
        if detail.media_type:
            rows.append(("media type", detail.media_type))
        if detail.document_id:
            rows.append(("document", detail.document_id))
    elif isinstance(detail, ReviewTriggerDefinition):
        rows.append(("schedule", detail.schedule))
        rows.append(("target", _public_name(detail.target)))
    elif isinstance(detail, ReviewClaimTypeDefinition):
        rows.append(("value", detail.value))
        rows.append(("cardinality", detail.cardinality))
        rows.append(("kinds", ", ".join(detail.subject_kinds)))
        rows.append(("roles", ", ".join(detail.roles)))
        rows.append(("evidence", detail.evidence_requirement))
        if detail.evidence:
            rows.append(("admits", ", ".join(detail.evidence)))
        if detail.description is not None:
            rows.append(("description", _summary_value_text(detail.description)))
    elif isinstance(detail, ReviewDocumentDefinition):
        rows.append(("title", detail.title))
        rows.extend((link.relation, _public_name(link.target)) for link in detail.links)
        if not detail.links:
            rows.append(("links", "none"))
    elif isinstance(detail, ReviewNoteDefinition):
        section = "/".join(detail.section)
        rows.append(("section", f"{file_shown(detail.file, file_paths)}#{section}"))
        rows.extend(("about", subject) for subject in detail.about)
    elif isinstance(detail, ReviewProviderDefinition):
        if detail.package is not None:
            source = "" if detail.materialization is None else f" ({detail.materialization})"
            rows.append(("package", f"{detail.package} {detail.version}{source}"))
        if detail.build is not None:
            rows.append(("build", detail.build))
        if detail.source_digest is not None:
            rows.append(("source_digest", detail.source_digest))
        rows.append(("control", detail.control_domain))
        if detail.capture_contracts:
            rows.append(("captures", ", ".join(detail.capture_contracts)))
        if not detail.operations:
            rows.append(("operations", "none"))
    if rows:
        lines.extend(_table([(label, printable(value)) for label, value in rows], "    "))
    if isinstance(detail, ReviewProviderDefinition):
        for operation in detail.operations:
            truncates = "  may truncate" if operation.may_truncate else ""
            lines.append(
                printable(
                    f"    op {operation.name}: {operation.effect}  "
                    f"{operation.in_} -> {operation.out}{truncates}"
                )
            )
            facts = [("serves", ", ".join(operation.serves)), ("entry", operation.entrypoint)]
            if operation.declared_endpoints:
                facts.append(("endpoints", ", ".join(operation.declared_endpoints)))
            if operation.requires_extras:
                facts.append(("extras", ", ".join(operation.requires_extras)))
            if operation.secrets:
                facts.append(("secrets", ", ".join(operation.secrets)))
            lines.extend(_table([(label, printable(value)) for label, value in facts], "      "))
    if isinstance(detail, ReviewMandateDefinition) and detail.scope:
        moves = any(scope.value is not None for scope in detail.scope)
        binds = any(scope.binds != "subject" for scope in detail.scope)
        header = ["ClaimType", "create", "revise", "retire"]
        header += ["value"] if moves else []
        header += ["binds"] if binds else []
        table: list[list[str]] = [header]
        for scope in detail.scope:
            row = [_public_name(scope.claim_type).removeprefix("ClaimType:")]
            for kind in MANDATE_CHANGE_KIND_ORDER:
                covered = scope.changes.of(kind)
                row.append("-" if covered is None else "|".join(covered.basis))
            if moves:
                value = scope.value
                row.append(
                    "-"
                    if value is None
                    else " ".join(
                        part
                        for part in (
                            None
                            if value.from_ is None
                            else "from " + "|".join(map(str, value.from_)),
                            None if value.to is None else "to " + "|".join(map(str, value.to)),
                        )
                        if part
                    )
                )
            if binds:
                row.append(scope.binds)
            table.append(row)
        lines.extend(_table(table, "    "))
    for change in item.changed:
        lines.append(
            f"    changed {change.field}: {_summary_value_text(change.before)} -> "
            f"{_summary_value_text(change.after)}"
        )
    return lines


def _why_lines(rationale: object) -> list[str]:
    """The proposal's rationale: its own line breaks kept, continuation lines indented.

    Each line still goes through ``printable``, so authored text cannot forge a
    line of output; a non-text rationale stays one compact cell.
    """

    value = getattr(rationale, "value", None)
    if not isinstance(value, str) or "\n" not in value.strip():
        return [f"Why: {_summary_value_text(rationale)}"]
    text_lines = value.strip().splitlines()
    if getattr(rationale, "truncated", False):
        text_lines[-1] += "..."
    return [
        f"Why: {printable(text_lines[0])}",
        *(f"  {printable(line)}".rstrip() for line in text_lines[1:]),
    ]


def rejection_reason_lines(counts: Mapping[str, int], *, truncated: bool = False) -> list[str]:
    if not counts:
        return []
    reasons = ", ".join(f"{code} ({count})" for code, count in counts.items())
    more = " (more in --detail)" if truncated else ""
    return [f"Instance rejections and withdrawals by reason: {reasons}{more}"]


def render_review_summary(
    review: ProposalReviewSummary,
    *,
    command: str | None = None,
    file_paths: Mapping[str, str] | None = None,
) -> str:
    """A proposal review summary as ``cruxible proposal review`` prints it.

    ``command`` is the review command a paging hint runs, when the text is shown
    by another verb (``proposal approve``); by default a hint names only flags.
    ``file_paths`` is the workspace file catalog the caller read: a cited file
    reads as its path (``file_shown``).
    """

    run = "" if command is None else f"{command} "
    lines = [f"Proposal: {review.proposal_id}", f"Candidate: {review.candidate_digest}"]
    if review.originating_line is not None:
        lines.append(
            f"Originating Line: {review.originating_line.identity.qualified} "
            f"{review.originating_line.artifact_digest}"
        )
    if review.rationale is not None:
        lines.extend(_why_lines(review.rationale))
    tier_badge = " [ADMIN REQUIRED]" if review.requires_admin else ""
    lines.append(
        f"Required tier: {review.required_tier}{tier_badge}; activation: {review.activation_policy}"
    )
    if review.requires_admin:
        lines.append("An administrator must activate this proposal.")
    for requirement in review.approval_requirements:
        lines.append(
            f"Approval: {requirement.role}, "
            f"{requirement.minimum_distinct_signers} distinct signer(s)"
        )
    if review.withheld is not None:
        lines.append(
            "Withheld: a proposed Claim cites a Capture this reader may not read; "
            "proposed values, definition fields and cited text are left out"
        )
    lines.extend(
        rejection_reason_lines(
            review.rejection_reason_counts, truncated=review.rejection_reason_counts_truncated
        )
    )
    if review.prior_refusal_member_count:
        lines.append(
            f"Earlier refusals: {review.prior_refusal_member_count} member(s); --detail for all"
        )
    if review.prior_refusal_coverage is not None:
        coverage = review.prior_refusal_coverage
        lines.append(
            f"Earlier refusal coverage: generation {coverage.indexed_through_generation} "
            f"of {coverage.accepted_generation} at summary build; --detail to refresh"
        )
    for guide in review.guidance:
        title = "" if guide.title is None else f" ({guide.title})"
        lines.append(
            f"Guidance for {_public_name(guide.definition)}: {_public_name(guide.document)}{title}"
        )
    if review.blast_radius is not None:
        from cruxible_client.contracts.get_text import blast_radius_lines

        lines.extend(blast_radius_lines(review.blast_radius, header="Blast radius"))
    for finding in review.findings:
        value = finding.value
        if isinstance(value, Mapping) and "code" in value:
            where = value.get("offending_element")
            lines.append(
                f"Finding: {value['code']}"
                + (f" at {where}" if where else "")
                + (f": {printable(str(value['message']))}" if value.get("message") else "")
            )
        else:
            lines.append(f"Finding: {_summary_value_text(finding)}")
    if review.findings_next_cursor:
        lines.append(f"More findings: {run}--findings-after {review.findings_next_cursor}")
    lines.append(
        f"Changes: {review.counts.created} created / {review.counts.revised} revised / "
        f"{review.counts.retired} retired"
    )
    for kind, counts in review.subject_kinds.items():
        lines.append(
            f"  {kind}: {counts.created} created / {counts.revised} revised / "
            f"{counts.retired} retired"
        )
    if review.subject_kinds_truncated:
        lines.append(
            f"  ({len(review.subject_kinds)} of {review.subject_kind_count} kinds shown; "
            "--json for all)"
        )
    if review.change_count:
        shown = len(review.changes)
        lines.append(
            f"Values ({review.change_count}):"
            if shown == review.change_count
            else f"Values ({review.change_count}; showing {shown}):"
        )
        why = review.rationale.value if review.rationale is not None else None
        for item in review.changes:
            lines.extend(
                review_change_lines(
                    item,
                    why=why if isinstance(why, str) else None,
                    file_paths=file_paths,
                    citations_by_id=review.citations or None,
                    cited_texts=review.cited_texts or None,
                )
            )
        if review.changes_next is not None:
            lines.append(f"More values: {run}--changes-from {review.changes_next}")
        if shown < review.change_count and review.change_counts:
            lines.append("Values by kind and field:")
            lines.extend(
                _table(
                    [
                        (row.subject_kind, row.field or "-", row.op, str(row.count))
                        for row in review.change_counts
                    ],
                    "  ",
                )
            )
            if review.change_counts_truncated:
                lines.append("  (more kinds and fields: --json)")
    if review.definition_count:
        # A workspace file's own CaptureContract, installed by its first citation,
        # is not a definition the reviewer judges: it is listed apart.
        installed = [item for item in review.definitions if _first_citation_contract(item)]
        judged = [item for item in review.definitions if not _first_citation_contract(item)]
        total = review.definition_count - len(installed)
        shown = len(judged)
        if total:
            lines.append(
                f"Definitions ({total}):"
                if shown == total and review.definitions_next is None
                else f"Definitions ({total}; showing {shown}):"
            )
        for definition in judged:
            lines.extend(review_definition_lines(definition, file_paths=file_paths))
        if installed:
            lines.append(f"Installed by a first file citation ({len(installed)}):")
            for definition in installed:
                lines.extend(review_definition_lines(definition, file_paths=file_paths))
        if review.definitions_next is not None:
            lines.append(f"More definitions: {run}--definitions-from {review.definitions_next}")
    if review.code_diffs:
        lines.append(f"Provider code changes ({len(review.code_diffs)}):")
        for code_item in review.code_diffs:
            header = f"  {code_item.provider} ({code_item.artifact_kind}, {code_item.action})"
            if code_item.wheel_digest is not None:
                header += f"  wheel_digest={code_item.wheel_digest}"
            if code_item.predecessor_wheel_digest is not None:
                header += f"  predecessor_wheel={code_item.predecessor_wheel_digest}"
            if code_item.source_digest is not None:
                header += f"  source_digest={code_item.source_digest}"
            if code_item.predecessor_source_digest is not None:
                header += f"  predecessor={code_item.predecessor_source_digest}"
            lines.append(header)
            if code_item.diff:
                for diff_line in code_item.diff.splitlines():
                    lines.append(f"    | {printable(diff_line)}")
                if code_item.diff_truncated:
                    lines.append("    | ... (truncated)")
    if review.item_reason_count:
        lines.append(f"Item reasons: {review.item_reason_count} (--detail to page them)")
    for group in review.groups:
        lines.append(
            f"Group {group.subject_kind} {group.disposition} "
            f"({sum(group.counts.model_dump().values())}) group={group.group}"
        )
        for row in group.rows:
            lines.append(f"  {row.path}: {_json_text(row.model_dump(mode='json'))}")
        if group.next_cursor:
            lines.append(
                f"  More rows: {run}--summary-group {group.group} --rows-after {group.next_cursor}"
            )
    if review.next_cursor:
        lines.append(f"More groups: {run}--summary-after {review.next_cursor}")
    lines.append(
        f"Stored fields grouped by kind: {run}--json --include-groups. "
        f"Every member's artifact and delta: {run}--detail"
    )
    return "\n".join(lines)


# -- authoring landings and intents --------------------------------------------


def landing_lines(outcome: AuthoringLanded | AuthoringProposed | AuthoringRefused) -> list[str]:
    """Whether an authored change landed, or why it stopped and what to run."""

    if outcome.status == "landed":
        at = short_oid(outcome.accepted_coordinate.git_oid)
        if outcome.unchanged:
            return [f"unchanged: identical to accepted state at {at}; nothing proposed"]
        return [f"landed: accepted at {at}"]
    lines = [outcome.message]
    if outcome.next:
        lines.append(f"next: {outcome.next}")
    return lines


def diagnostic_lines(diagnostics: Iterable[Any]) -> list[str]:
    """A refusal's diagnostics: code, where, the message, then each repair."""

    lines: list[str] = []
    for item in diagnostics:
        where = getattr(item, "offending_element", None)
        lines.append(f"  {item.code}" + (f" at {where}" if where else "") + f": {item.message}")
        for repair in getattr(item, "repair", None) or getattr(item, "repairs", None) or ():
            text = (
                repair.get("description")
                if isinstance(repair, Mapping)
                else getattr(repair, "description", None)
            )
            if text:
                lines.append(f"    repair: {text}")
    return lines


def render_intent(
    *,
    intent_id: object,
    revision: object,
    state: str,
    proposal_id: str | None,
    outcome: AuthoringLanded | AuthoringProposed | AuthoringRefused | None,
    diagnostics: Sequence[Any],
) -> str:
    """An authoring intent: its state, its proposal and outcome, and why it refused."""

    lines = [f"intent {intent_id} revision {revision}: {state}"]
    if proposal_id is not None:
        lines.append(f"proposal: {proposal_id}")
    if outcome is not None:
        lines.extend(landing_lines(outcome))
    lines.extend(diagnostic_lines(diagnostics))
    return "\n".join(lines)


def vocabulary_plan_lines(plan: VocabularyPlan) -> list[str]:
    """A vocabulary plan as ``cruxible vocabulary plan`` prints it."""

    lines = [f"Vocabulary plan: {plan.path} (based on {plan.based_on.git_oid[:12]})"]
    if plan.claims:
        lines.append("Claims:")
        for claim in plan.claims:
            change = (
                f"becomes {claim.becomes}"
                if claim.action == "re_author"
                else f"retires ({claim.reason})"
            )
            lines.append(f"  {claim.claim} {claim.subject} {claim.field}: {claim.value} {change}")
    changes = plan.changes
    lines.append("Changes:" if changes else "Changes: none")
    for entry in changes:
        lines.append(
            f"  {entry.action} {entry.definition}"
            + (f" ({', '.join(entry.changed)})" if entry.changed else "")
            + (
                f" ({entry.live_claims} live Claim(s) retire with it)"
                if entry.live_claims is not None
                else ""
            )
            + (f" kit={entry.kit}" if entry.kit else "")
        )
    left = [entry for entry in plan.entries if entry.action == "not_in_file"]
    if left:
        lines.append(f"Not in file (left as they are): {len(left)}")
        for entry in left:
            lines.append(f"  {entry.definition}" + (f" kit={entry.kit}" if entry.kit else ""))
    preflight = plan.preflight
    verdict = preflight.verdict.replace("_", " ")
    lines.append(f"Preflight: {verdict}" + (f": {preflight.note}" if preflight.note else ""))
    for item in () if preflight.frontier is None else preflight.frontier.diagnostics:
        lines.append(f"  {item.code} at {item.offending_element}: {item.message}")
    for warning in () if preflight.lint is None else preflight.lint.warnings:
        meaning = CLAIM_TYPE_LINT_TEXT.get(warning.code)
        lines.append(
            f"  lint {warning.code} ({warning.artifact})"
            + ("" if meaning is None else f": {meaning}")
        )
    return lines


def render_vocabulary_export(result: VocabularyExportResult) -> str:
    """What ``cruxible vocabulary export`` prints for one export."""

    state = "Wrote" if result.status == "written" else "Already current:"
    return (
        f"{state} {result.path} ({result.kinds} kind(s), {result.fields} field(s)) "
        f"at {result.based_on.git_oid[:SHORT_OID]}"
    )


def render_vocabulary_apply(result: VocabularyApplyResult) -> str:
    """What ``cruxible vocabulary apply`` prints: the plan, then how it landed."""

    lines = vocabulary_plan_lines(result.plan)
    if result.status == "unchanged":
        lines.append("Nothing to apply.")
    elif result.status == "refused":
        lines.append("Refused: nothing was submitted.")
        if result.moved:
            lines.append(f"Changed since the file's export: {', '.join(result.moved)}")
    elif result.outcome is not None:
        lines.append(str(result.outcome))
    if result.next:
        lines.append(f"Next: {result.next}")
    return "\n".join(lines)


# -- next -----------------------------------------------------------------------------

#: What each placeholder a repair command leaves (`operands_to_add`) stands for.
NEXT_OPERAND_PLACEHOLDER_TEXT: dict[str, str] = {
    "because": "<TEXT> (why, in your words)",
    "file": "<FILE#ANCHOR> (the file and anchor holding the new text)",
    "capture": "<CAP> (the fresh Capture's handle)",
    "value": "<VALUE> (the new value)",
}


def next_input_lines(item: NextItem) -> list[str]:
    """A missing Line input's row: the file, its parameter, its description as written."""

    detail = item.detail if isinstance(item.detail, dict) else {}
    if item.reason != "line_input_missing" or not isinstance(detail.get("relative_path"), str):
        return []
    parameter = detail.get("parameter")
    lines = [
        f"needs file {detail['relative_path']}"
        + (f" (parameter {parameter})" if isinstance(parameter, str) else "")
    ]
    if isinstance(detail.get("description"), str):
        lines.append(f"  {detail['description']}")
    return lines


def _short_digest(value: object) -> str:
    return "-" if not isinstance(value, str) else value.rpartition(":")[2][:SHORT_OID]


def next_stale_input_lines(item: NextItem) -> list[str]:
    """A stale dependency's row: each input as ``--json`` carries it, one line each.

    An unobserved end names the end Subject and the retired observation; a
    changed input names its Claim, the version used and the current one.
    """

    detail = item.detail if isinstance(item.detail, dict) else {}
    inputs = detail.get("stale_inputs")
    if item.reason != "claim_dependency_stale" or not isinstance(inputs, list):
        return []
    lines: list[str] = []
    for entry in inputs:
        if not isinstance(entry, dict):
            continue
        source = str(entry.get("source_claim_identity", "-")).removeprefix("Claim:")
        reasons = ",".join(
            str(reason).removeprefix("cruxible.impact.")
            for reason in entry.get("impact_reasons") or ()
        )
        end = entry.get("subject_end")
        current = _short_digest(entry.get("current_artifact_digest"))
        used = _short_digest(entry.get("used_artifact_digest"))
        if isinstance(end, str) and end:
            line = f"end unobserved: {end.removeprefix('Subject:')}  retired={source}  used={used}"
        else:
            line = f"input changed: {source}  current={current}  used={used}"
            line += f"  reasons={reasons}" if reasons else ""
        if entry.get("lineage_complete") is False:
            line += "  lineage incomplete"
        lines.append(line)
    return lines


def next_citation_drift_lines(item: NextItem) -> list[str]:
    """A drifted citation's source kind, source identity and drift state, when known."""

    detail = item.detail if isinstance(item.detail, dict) else {}
    if item.reason != "citation_drifted":
        return []
    source_kind = detail.get("source_kind")
    if not isinstance(source_kind, str) or not source_kind:
        return []
    logical = detail.get("logical_source")
    source_id: str | None = None
    if isinstance(logical, Mapping) and isinstance(logical.get("identity"), str):
        source_id = logical["identity"]
    elif isinstance(logical, str) and logical:
        source_id = logical
    elif isinstance(detail.get("source_id"), str) and detail["source_id"]:
        source_id = str(detail["source_id"])
    drift_state = detail.get("drift_state")
    line = f"source: {source_kind}"
    if source_id:
        line += f" {source_id}"
    if isinstance(drift_state, str) and drift_state:
        line += f" ({drift_state})"
    return [line]


def next_run_failure_lines(item: NextItem) -> list[str]:
    """A failed Line run's row: the run, its failure code and its cause, if recorded."""

    detail = item.detail if isinstance(item.detail, dict) else {}
    if item.reason != "line_run_failed" or not isinstance(detail.get("run_id"), str):
        return []
    lines = [
        f"run {detail['run_id']} failed"
        + (f" ({detail['failure_code']})" if detail.get("failure_code") else "")
        + (f" at {detail['finalized_at']}" if detail.get("finalized_at") else "")
    ]
    cause = detail.get("cause")
    if isinstance(cause, dict):
        lines.append(
            f"Cause: {cause.get('node_id')}: "
            f"{cause.get('kind') or cause.get('provider_code')}: {cause.get('message')}"
        )
    return lines


#: A proposal row names this many ``kind/id field`` slots inline; a larger one
#: counts the rest and names the review that lists them.
NEXT_TOUCHES_SHOWN = 3


def next_claim_about(item: NextItem) -> str | None:
    """What a Claim row is about, as ``kind/id field``: its Subject and predicate.

    A proposal row names the ``kind/id field`` slots its Claims would write: up
    to ``NEXT_TOUCHES_SHOWN``, then ``+N more`` and the review that lists them.
    """

    touches = item.detail.get("touches") if isinstance(item.detail, dict) else None
    if isinstance(touches, list) and touches:
        shown = "; ".join(str(touch) for touch in touches[:NEXT_TOUCHES_SHOWN])
        rest = len(touches) - NEXT_TOUCHES_SHOWN
        if rest <= 0:
            return shown
        return f"{shown}; +{rest} more: cruxible proposal review {item.subject_identity}"
    predicate = item.detail.get("predicate") if isinstance(item.detail, dict) else None
    subject = item.detail.get("subject") if isinstance(item.detail, dict) else None
    if not isinstance(subject, str) or not subject.startswith("subjects/"):
        subject = next(
            (ref for ref in item.related_identities if ref.startswith("subjects/")), None
        )
    if not isinstance(predicate, str) or subject is None:
        return None
    subject_name = subject.removeprefix("subjects/").removesuffix(".json")
    if "#" in item.subject_identity and item.subject_identity.partition("#")[0] == subject_name:
        return None
    return f"{subject_name} {predicate}"


def next_requirement_hint(
    requires: NextRepairRequirement | None, *, author: str | None = None
) -> str:
    """What running a withheld repair needs, in one phrase.

    ``author`` names the actor an ``author``-gated repair (a stale proposal's
    readmit) waits on, from the row's ``actor_id``.
    """

    if requires is None:
        return "this caller cannot run it"
    from cruxible_client.contracts.repairs import REPAIR_COMMAND_PATHS

    path = REPAIR_COMMAND_PATHS.get(requires.operation)
    # Name the verb a CLI caller runs; the MCP tool name only when no verb maps.
    label = requires.tool if path is None else f"cruxible {path}"
    needs = []
    if "tier" in requires.because:
        needs.append(f"the {requires.tier} tier")
    if "allowlist" in requires.because:
        needs.append(f"MCP tool {requires.tool} in CRUXIBLE_MCP_TOOLS")
    if "profile" in requires.because:
        needs.append(f"the {requires.profile} MCP tool profile")
    if "author" in requires.because:
        needs.append(f"the proposal's author ({author or 'unknown actor'})")
    refusal = requires.authoring_refusal
    if "authoring" in requires.because and refusal is not None:
        # The identity repair comes first: no tier helps a caller that cannot author.
        needs.insert(0, f"a caller that can author ({refusal.code}: {refusal.detail})")
    return f"{label} needs " + " and ".join(needs)


def next_repair_hint(repair: NextRepair) -> str:
    """The runnable command, or else the operation and the change it must make."""

    if repair.command is not None:
        return repair.command
    operation = "hand edit" if repair.operation == "hand_edit" else repair.operation
    return f"{operation} {repair.target}: {repair.required_change}"


#: Facet states the status header shows; healthy and unobserved facets stay quiet.
NEXT_STATUS_ATTENTION = {
    "instance": {"decommissioned"},
    "floor": {"missing", "stale"},
    "ledger_mirror": {"behind", "never_published"},
    "provider_lane": {"unavailable"},
    "procedure_catalog": {"missing"},
    "compiler": {"upgrade_available"},
    "line_dispatch": {"due"},
    "consumers": {"lagging"},
    "triggers": {"unscheduled"},
}


def next_status_lines(status: NextStatus) -> list[str]:
    """The environment facets that need attention, above the work rows."""

    lines: list[str] = []
    if status.blocking:
        lines.append("BLOCKING: this instance refuses every write.")
    for facet, states in NEXT_STATUS_ATTENTION.items():
        health: NextHealth = getattr(status, facet)
        if health.state not in states:
            continue
        repair = health.repair
        hint = None if repair is None else repair.command or repair.required_change
        if health.repair_hidden:
            hint = f"(repair withheld: {next_requirement_hint(health.repair_requires)})"
        label = facet.replace("_", " ")
        lines.append(f"Status: {label} {health.state}" + (f"  next={hint}" if hint else ""))
    arms = (
        status.consumers.detail.get("line_enablements")
        if isinstance(status.consumers.detail, dict)
        else None
    )
    if isinstance(arms, dict) and (arms.get("stalled") or arms.get("stopped")):
        lines.append(
            f"Status: line enablements stalled={arms.get('stalled', 0)} "
            f"stopped={arms.get('stopped', 0)}"
            "  next=cruxible orient --section lines"
        )
    return lines


def next_lines(
    *,
    status: NextStatus,
    items: Sequence[NextItem],
    delta_since: str | None = None,
    removed_item_ids: Iterable[str] = (),
    unobserved: Sequence[str] = (),
    brief: bool = False,
    total_items: int | None = None,
    next_cursor: str | None = None,
    leased_count: int = 0,
    include_claimed: bool = False,
) -> list[str]:
    """A ``next`` queue as ``cruxible next`` prints it.

    ``unobserved`` are the workspace-derived reasons for each unobserved domain
    (the caller reads the workspace; this reads only what it is given).
    """

    lines = next_status_lines(status)
    removed_list = tuple(removed_item_ids)
    if not items and not removed_list:
        lines.append(
            "No changes since the requested queue digest."
            if delta_since is not None
            else "No repair work in the observed domains."
        )
    for item in items:
        change = "added  " if delta_since is not None else ""
        row = f"{change}{item.severity}  {item.reason}  {item.subject_identity}"
        about = next_claim_about(item)
        if about is not None:
            row += f"  ({about})"
        if item.lease is not None:
            row += f"  [leased by {item.lease.principal_id} until {item.lease.expires_at}]"
        if item.repair is None:
            author = item.detail.get("actor_id") if isinstance(item.detail, dict) else None
            needs = next_requirement_hint(
                item.repair_requires, author=author if isinstance(author, str) else None
            )
            lines.append(row + ("" if brief else f"  repair withheld: {needs}"))
            if not brief:
                for finding in item.findings:
                    lines.append(
                        f"  also: {finding.severity}  {finding.reason}  {finding.subject_identity}"
                    )
            continue
        if brief:
            lines.append(row + (f"  next={item.repair.command}" if item.repair.command else ""))
            continue
        lines.append(f"{row}  next={item.repair.operation}")
        for line in (
            *next_run_failure_lines(item),
            *next_input_lines(item),
            *next_stale_input_lines(item),
            *next_citation_drift_lines(item),
        ):
            lines.append(f"  {line}")
        lines.append(f"  repair: {next_repair_hint(item.repair)}")
        command = item.detail.get("repair_command") if isinstance(item.detail, dict) else None
        if isinstance(command, str) and command.strip() and command.strip() != item.repair.command:
            lines.append(f"  command: {command.strip()}")
        for alternative in item.repair.alternatives:
            lines.append(f"  or: {next_repair_hint(alternative)}")
        operands = dict.fromkeys(
            (
                *item.repair.operands_to_add,
                *(op for alt in item.repair.alternatives for op in alt.operands_to_add),
            )
        )
        if operands:
            lines.append(
                "  fill in: " + ", ".join(NEXT_OPERAND_PLACEHOLDER_TEXT[op] for op in operands)
            )
        for finding in item.findings:
            lines.append(
                f"  also: {finding.severity}  {finding.reason}  {finding.subject_identity}"
            )
    if delta_since is not None:
        for removed_id in removed_list:
            lines.append(f"removed  {removed_id}")
    if leased_count > 0 and not brief:
        noun = "item" if leased_count == 1 else "items"
        visibility = (
            "active in queue (included)." if include_claimed else "hidden by active leases."
        )
        lines.append(f"Leased: {leased_count} {noun} {visibility}")
    if unobserved and not brief:
        lines.append("Unobserved: " + "; ".join(unobserved))
    if next_cursor is not None:
        lines.append(f"Showing {len(items)} of {total_items} rows. Next: --cursor {next_cursor}")
    return lines


# -- identity, kits, proposals, Lines, the inbox and Runbooks ------------------
#
# The CLI prints the inbox, Line enablement, Runbook and proposal-list lines
# below; the SDK's ``print()`` of the same result shows them, and its
# ``repr()`` is their first line. Whoami, kit status and approval receipts get
# a short text here for the SDK (S1: never a model dump).


def whoami_lines(result: Any) -> list[str]:
    """Who a connection acts as, its tier, its principal and whether it can author."""

    source = {
        "runtime_credential": f"credential {result.credential_label}",
        "unbound_credential": f"credential {result.credential_label}, bound to no principal",
        "principal_claim": "principal setting",
        "local_operator": "local operator",
    }[result.actor_id_source]
    trust = "" if result.authenticated else "; unauthenticated"
    lines = [
        f"actor: {result.actor_id or 'none'} ({source}{trust})",
        f"mode: {result.credential_permission_mode}; principal "
        f"{result.principal_registration_status or 'none'}; principals "
        f"{', '.join(result.active_principal_ids) or 'none'}",
    ]
    refusal = result.authoring_refusal
    if refusal is None:
        lines.append("can author: yes")
    else:
        lines.extend((f"can author: no ({refusal.code})", f"  why: {printable(refusal.detail)}"))
    lines.append(f"coordinate: {short_oid(result.coordinate.git_oid)}")
    return lines


def kit_status_lines(result: Any) -> list[str]:
    """Installed kits with their providers, and kit adds still under way."""

    if not result.kits and not result.resumes:
        return ["No kits installed."]
    lines = ["kits: " + (", ".join(f"{kit.kit_id} {kit.version}" for kit in result.kits) or "none")]
    for resume in result.resumes:
        line = f"{resume.kit_id} {resume.version}: kit add {resume.state}"
        if resume.waiting_on:
            line += f"; waiting on provider install {', '.join(resume.waiting_on)}"
        if resume.proposal_id is not None:
            line += f"; proposal {resume.proposal_id}"
        lines.append(line)
    for kit in result.kits:
        lines.append(f"{kit.kit_id} {kit.version} content {kit.content_digest}")
        for provider in kit.providers:
            lines.append(
                f"  provider {provider.provider_id} ({provider.package} {provider.version}): "
                f"{provider.state}"
            )
        if kit.drifted:
            lines.append(f"  edited locally: {len(kit.drifted)} paths")
    return lines


def _activation_line(receipt: Any) -> str:
    where = (
        "lost the race (accepted main moved)"
        if receipt.status == "lost_cas"
        else f"accepted at {short_oid(receipt.accepted_coordinate.git_oid)}"
        if receipt.accepted_coordinate is not None
        else receipt.status
    )
    return f"activated {receipt.proposal_id} by {receipt.activated_by}: {where}"


def approval_result_lines(result: Any) -> list[str]:
    """An approval, activation or recompilation receipt: what was signed and what landed.

    ``by`` is the principal whose key signed; ``sent by`` the connection that
    submitted it, which is also who activated in the same call.
    """

    tag = result.tag
    if tag == "playbill-activation-receipt-v1":
        lines = [_activation_line(result)]
    elif tag == "cruxible-proposal-recompiled-v1":
        if result.status == "already_live":
            return [f"{result.source_proposal_id}: already live at the head; nothing to review"]
        same = "same members" if result.members_identical else "members changed"
        lines = [
            f"{result.source_proposal_id} recompiled as {result.proposal_id} ({same}); "
            f"not signed: {result.status.replace('_', ' ')}"
        ]
    else:
        sent = (
            "" if result.submitted_by == result.signer_id else f" (sent by {result.submitted_by})"
        )
        lines = [f"approved {result.proposal_id} by {result.signer_id}{sent}"]
        if result.activation is not None:
            lines.append(_activation_line(result.activation))
        elif result.not_activated is not None:
            waiting = ""
            if result.not_activated == "approvals_remaining":
                parts = [f"{result.approvals_remaining} remaining"]
                for label, names in (
                    ("required", result.required_signers),
                    ("eligible", result.eligible_signers),
                ):
                    if names:
                        parts.append(f"{label} {', '.join(names)}")
                waiting = f" ({'; '.join(parts)})"
            lines.append(f"not activated: {result.not_activated.replace('_', ' ')}{waiting}")
    if getattr(result, "readmits", None):
        lines.append(f"readmits {result.readmits}")
    return lines


def proposal_list_lines(result: Any) -> list[str]:
    """One page of proposals, one row each, then the coordinate and the next page."""

    lines = ["STATUS  TERMINAL_REASON  PROPOSAL_ID  TARGET_REF  COORDINATE_TIME"]
    for entry in result.entries:
        terminal = ",".join(entry.incomplete_reasons) or entry.terminal_reason or "-"
        lines.append(
            f"{entry.status}  {terminal}  {entry.proposal_id}  "
            f"{entry.target_ref or '-'}  {entry.admitted_at or '-'}"
        )
        if entry.superseded_by is not None:
            lines.append(f"  superseded_by: {entry.superseded_by}")
        if entry.closed_reason is not None:
            # Who closed it, when, and why; `get PROPOSAL_ID` has the reason whole.
            reason = printable(entry.closed_reason)
            cut = reason if len(reason) <= 200 else reason[:199] + "…"
            lines.append(
                f"  {entry.terminal_reason} by {entry.closed_by} at {entry.closed_at}: {cut}"
            )
        if entry.stale_paths:
            from cruxible_client.contracts.get_text import definition_path_name

            # Public kind-qualified names; --json keeps the exact paths.
            shown = ", ".join(definition_path_name(path) for path in entry.stale_paths[:5])
            more = len(entry.stale_paths) - 5
            lines.append(
                f"  changed since its base: {shown}" + (f" and {more} more" if more > 0 else "")
            )
    lines.append(f"Coordinate: {result.coordinate.git_oid}")
    return lines


def proposal_list_sdk_lines(result: Any) -> list[str]:
    """The page as the SDK prints it: the CLI's rows, then the SDK call for the next page."""

    lines = proposal_list_lines(result)
    if result.next_cursor is not None:
        status = "" if result.status_filter is None else f"status={result.status_filter!r}, "
        lines.append(f"Truncated. Next: cx.proposals({status}cursor={result.next_cursor!r})")
    return lines


def proposal_list_summary(result: Any) -> str:
    """A proposal page on one line: how many, by status, and whether more follow."""

    counts: dict[str, int] = {}
    for entry in result.entries:
        counts[entry.status] = counts.get(entry.status, 0) + 1
    by = ", ".join(f"{status} {count}" for status, count in sorted(counts.items()))
    more = "; more: next_cursor" if result.next_cursor else ""
    count = len(result.entries)
    return f"{count} proposal{'' if count == 1 else 's'}" + (f" ({by})" if by else "") + more


def line_enablement_lines(result: Any) -> list[str]:
    """A Line's enablement after enable or disable: state, who, through when, pending."""

    state = "enabled" if result.state == "enabled" else f"stopped ({result.stop_reason})"
    unchanged = {
        "already_enabled": "already enabled",
        "already_disabled": "already disabled",
        "would_enable": "preview: would enable",
        "would_reenable": "preview: would re-enable",
        "would_disable": "preview: would disable",
    }
    note = unchanged.get(result.outcome or "")
    lines = [
        f"{result.line}: {state}" + (f" ({note}; nothing changed)" if note else ""),
        f"Enabled by: {result.enabled_by.label} at {result.enabled_at.isoformat()}",
        f"Matched through: {result.evaluated_until.isoformat()}",
        f"Pending: {result.pending_automatic} automatic, "
        f"{result.pending_explicit} awaiting explicit dispatch",
    ]
    if result.detail:
        lines.append(result.detail)
    return lines


def inbox_row(envelope: Any) -> str:
    """One inbox item: status, short id, Line, how often seen, when last posted."""

    from cruxible_client.contracts.temporal import format_datetime

    seen = f"x{envelope.occurrences}" if envelope.occurrences > 1 else "-"
    # A decided item that recurred keeps its decision; say how often it was seen since.
    prior = (
        f" (+{envelope.recurred_since_disposition} since)"
        if envelope.status != "unread" and envelope.recurred_since_disposition
        else ""
    )
    return (
        f"{envelope.status}{prior}  {envelope.item_id[:16]}  {envelope.line}  {seen}  "
        f"{format_datetime(envelope.last_sighting.posted_at)}"
    )


def inbox_disposition_line(result: Any) -> str:
    """An ack, dismiss or link: the item's row, and whether this call changed it."""

    return inbox_row(result.item) + ("" if result.recorded else "  (unchanged)")


def inbox_item_lines(result: Any) -> list[str]:
    """One inbox item whole: envelope, sightings, latest dispositions, then the payload."""

    import json

    from cruxible_client.contracts.temporal import format_datetime

    envelope = result.item
    lines = [
        inbox_row(envelope),
        f"Item: {envelope.item_id}",
        f"Procedure: {envelope.procedure} node {envelope.node_id}",
        f"Seen {envelope.occurrences} time(s)",
    ]
    for label, sighting in (
        ("First", envelope.first_sighting),
        *(("Recent", item) for item in envelope.recent_sightings),
    ):
        shown_caps = ", ".join(sighting.source_capture_digests)
        if getattr(sighting, "source_captures_truncated", False):
            total_caps = int(getattr(sighting, "source_capture_count", 0))
            if shown_caps:
                extra = max(0, total_caps - len(sighting.source_capture_digests))
                shown_caps = f"{shown_caps} (+{extra} more of {total_caps})"
            else:
                shown_caps = f"(see recent; {total_caps} captures)"
        lines.append(
            f"{label}: {sighting.run_id} at {format_datetime(sighting.posted_at)} captures "
            f"{shown_caps or '-'}"
        )
    if envelope.disposition_count > len(result.recent_dispositions):
        lines.append(
            f"Dispositions: latest {len(result.recent_dispositions)} of "
            f"{envelope.disposition_count}"
        )
    for disposition in result.recent_dispositions:
        detail = getattr(disposition, "reason", None) or (
            disposition.target.model_dump(mode="json") if hasattr(disposition, "target") else ""
        )
        lines.append(
            f"Disposition: {disposition.disposition} by {disposition.actor_id} at "
            f"{format_datetime(disposition.decided_at)} {detail}".rstrip()
        )
    lines.extend(json.dumps(result.payload, indent=2, sort_keys=True).splitlines())
    return lines


def runbook_target_text(target: Any) -> str:
    """A Runbook step's target: ``Line:NAME``, ``Procedure:NAME`` or ``action:NAME``."""

    if target.kind == "line":
        return f"Line:{target.line.target.name}"
    if target.kind == "procedure":
        return f"Procedure:{target.procedure.target.name}"
    return f"action:{target.action}"


def inbox_counts_text(counts: Any) -> str:
    """``inbox 0 new, 100 seen again``: new items apart from re-sightings, when known."""

    new, again = counts.inbox_new, counts.inbox_seen_again
    if counts.inbox is None:
        text = "inbox ?"
    elif counts.inbox == 0 or new is None or again is None:
        text = f"inbox {counts.inbox}"
    else:
        text = f"inbox {new} new" + (f", {again} seen again" if again else "")
    return text + (f", {counts.inbox_unposted} over the cap" if counts.inbox_unposted else "")


def run_counts_text(counts: Any) -> str:
    """A run's counts on one line; incompleteness and refusals named."""

    parts = [
        f"written {counts.written} (settled {counts.settled}, proposed {counts.proposed})",
        f"unchanged {counts.unchanged}",
    ]
    if counts.retired:
        parts.append(f"retired {counts.retired}")
    if getattr(counts, "held", 0):
        parts.append(f"held {counts.held}")
    refused = f"refused {counts.refused}"
    if counts.top_refusals:
        details = []
        for item in counts.top_refusals:
            detail = f"{item.code} {item.count}"
            if item.code == "held_disagrees" and item.target:
                held = item.held_role or "unknown"
                incoming = item.incoming_role or "unknown"
                detail += f" at {item.target} (held {held}, incoming {incoming})"
            details.append(detail)
        refused += " (" + ", ".join(details) + ")"
    parts.append(refused)
    parts.append(inbox_counts_text(counts))
    if not counts.complete:
        reasons = ", ".join(f"{r.node} {r.kind}" for r in counts.incomplete_reasons)
        parts.append("INCOMPLETE" + (f" ({reasons})" if reasons else ""))
    return "; ".join(parts)


def runbook_run_lines(result: Any) -> list[str]:
    """A Runbook run: how it ended, top-level gate outcome, then each step's details."""
    from cruxible_client.contracts.gate_outcome import gate_outcome_summary_line

    stopped = (
        f"stopped at step {result.stopped_at_step} ({result.stop_reason})"
        if result.status == "stopped"
        else "completed"
    )
    if result.attention_steps:
        listed = ", ".join(str(item) for item in result.attention_steps)
        stopped += (
            f"; needs attention: step{'s' if len(result.attention_steps) > 1 else ''} {listed}"
        )
    lines = [f"Runbook {result.runbook}: {stopped}  [{result.run_id}]"]
    gate = getattr(result, "gate_outcome", None)
    if gate is not None:
        lines.append(gate_outcome_summary_line(gate))
    for step in result.steps:
        from_proc = getattr(step, "from_procedure", None)
        accepted_oid = getattr(step, "accepted_git_oid", None)
        extra = [
            *([f"via Procedure:{from_proc}"] if from_proc else []),
            *([step.run_id] if step.run_id else []),
            *([f"accepted {accepted_oid[:12]}"] if accepted_oid else []),
            *(f"proposal {item}" for item in step.proposal_ids),
            *([f"event {step.event_id}"] if step.event_id is not None else []),
            *([step.code] if step.code else []),
        ]
        lines.append(
            f"  {step.step:>2}  {step.status:<11} {runbook_target_text(step.target)}"
            + (f"  ({', '.join(extra)})" if extra else "")
        )
        if step.status in {"skipped", "failed"} and step.message:
            lines.append(f"      {step.message}")
        affected = tuple(getattr(step, "affected_identities", ()) or ())
        if affected:
            shown = ", ".join(affected[:8])
            if len(affected) > 8:
                shown += f" (+{len(affected) - 8} more)"
            lines.append(f"      affected: {shown}")
        step_repair = getattr(step, "repair", None)
        if step_repair and step.status in {"failed", "proposed"}:
            lines.append(f"      repair: {step_repair}")
        if step.counts is not None:
            mark = "!" if step.counts.needs_attention else " "
            lines.append(f"    {mark} {run_counts_text(step.counts)}")
    return lines


def _byte_size_text(size: int) -> str:
    """``1 MiB``, ``64 KiB``, ``300 bytes``: a byte count in the largest exact unit."""

    for unit, scale in (("GiB", 1 << 30), ("MiB", 1 << 20), ("KiB", 1 << 10)):
        if size >= scale and size % scale == 0:
            return f"{size // scale} {unit}"
    return f"{size} bytes"


_RUNBOOK_INPUT_NOUNS = {
    "workspace_file": "file",
    "workspace_glob": "files",
    "fetch": "fetch",
    "trigger_capture": "capture",
}


def _runbook_input_lines(item: Any) -> list[str]:
    """One step input: what, where, its format and limits, presence; its description as written."""

    where = item.location
    if item.kind == "trigger_capture":
        where = f"{item.capture_contract} (handed over by its Trigger)"
    elif where is None:
        where = "(set by the run)"
    facts = [item.format] if item.format else []
    limits = item.limits
    if limits.max_files is not None:
        facts.append(f"at most {limits.max_files} files")
    if limits.max_bytes is not None:
        each = " each" if limits.max_files is not None else ""
        # coldcli-15: the budget is the CaptureContract's; a fetch's own
        # max_bytes (the Line parameter) is a separate, request-side limit.
        facts.append(f"at most {_byte_size_text(limits.max_bytes)}{each} per its CaptureContract")
    if limits.request_max_bytes is not None and limits.request_max_bytes != limits.max_bytes:
        facts.append(f"request max_bytes {_byte_size_text(limits.request_max_bytes)}")
    if item.parameter is not None:
        facts.append(f"parameter {item.parameter}")
    text = f"needs  {_RUNBOOK_INPUT_NOUNS[item.kind]} {where}"
    if facts:
        text += f" ({', '.join(facts)})"
    if item.state is not None:
        text += f": {item.state}" + (f" ({item.refused})" if item.refused else "")
    lines = [text]
    if item.origins is not None:
        lines.append(f"  origins {', '.join(item.origins)}")
    if item.description is not None:
        lines.append(f"  {item.description}")
    return lines


def runbook_preview_lines(preview: Any) -> list[str]:
    """A Runbook's static preview: what each step reads, writes, calls, needs and settles."""

    lines = [
        f"Runbook {preview.runbook} "
        "(preview: definitions, and whether each workspace file is there; nothing ran)"
    ]
    for step in preview.steps:
        head = f"  {step.step:>2}  {runbook_target_text(step.target)}"
        if step.unavailable:
            lines.append(head + "  unavailable: the run would stop here")
            continue
        excluded = getattr(step, "excluded", None)
        if excluded is not None:
            from_proc = getattr(step, "from_procedure", None)
            lines.append(head + f"  (from Procedure:{from_proc})  left out: takes an event")
            continue
        if step.action_effect is not None:
            lines.append(head + f"  effect {step.action_effect}")
            continue
        if step.target.kind == "procedure":
            lines.append(head + "  (0 lines configured)")
            for write in step.writes:
                lines.append(
                    f"      would write {write.subject_kind}: {', '.join(write.claim_types)}"
                )
            continue
        from_proc = getattr(step, "from_procedure", None)
        proc_note = f"  {step.procedure}" if step.procedure else ""
        if from_proc:
            proc_note += f"  (from Procedure:{from_proc})"
        lines.append(head + proc_note)
        for read in step.reads:
            source = f"query {read.query}" if read.query else "claims"
            late = " (late)" if read.late else ""
            lines.append(f"      reads  {source}{late}: {', '.join(read.claim_types)}")
        for write in step.writes:
            lines.append(f"      writes {write.subject_kind}: {', '.join(write.claim_types)}")
        for call in step.calls:
            bound = (
                f" -> Provider:{short_provider_build(call.build)} {call.operation}"
                if call.build
                else ""
            )
            capability = f"  (capability {call.capability})" if call.capability else ""
            lines.append(f"      calls  {call.slot}{bound}{capability}")
        for item in step.inputs:
            for line in _runbook_input_lines(item):
                lines.append(f"      {line}")
        if step.authority is not None:
            authority = step.authority
            settles = ", ".join(item.claim_type for item in authority.settles) or "nothing"
            proposes = ", ".join((*authority.proposes, *authority.proposes_creation)) or "nothing"
            lines.append(f"      settles {settles}; proposes {proposes}")
            if authority.may_stop_run:
                lines.append("      may stop the run: writes can go to review")
        for cascade in step.cascades:
            where = "in runbook" if cascade.in_runbook else "outside"
            lines.append(
                f"      fires  {cascade.trigger} ({cascade.schedule}) -> {cascade.target} [{where}]"
            )
    for problem in preview.order_problems:
        steps_text = ", ".join(map(str, problem.written_by_steps))
        detail = (
            f"written only by later step(s) {steps_text}"
            if problem.kind == "reads_later_write"
            else f"written only by step(s) {steps_text}, which run no Line"
            if problem.kind == "reads_unbound_write"
            else "written by no Line (direct entry only)"
        )
        lines.append(f"  order: step {problem.step} reads {problem.claim_type}: {detail}")
    return lines
