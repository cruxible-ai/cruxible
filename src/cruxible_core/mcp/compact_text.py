"""Compact ``content[0].text`` and ``structuredContent`` rendering for MCP tool results.

Every Cruxible MCP tool publishes a typed Pydantic ``outputSchema`` and returns
valid ``structuredContent`` conforming to it. FastMCP's default serialization
repeats coordinates, format tags, prose echoes, and healthy status telemetry on
every call across both ``content[0].text`` (read by unstructured clients) and
``structuredContent`` (read directly by MCP 2025-06-18 structured clients such
as Codex). This module compacts both surfaces together for ``cruxible_next``,
``cruxible_write``, ``cruxible_query``, ``cruxible_orient``, and
``cruxible_get`` while keeping ``structuredContent`` strictly valid against
each tool's advertised ``outputSchema`` and leaving HTTP/SDK wire contracts
untouched.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from typing import Any

from mcp import types as mcp_types

from cruxible_client.contracts.primitives import compact_json

#: Environment health states on ``cruxible_next`` that require attention.
_NEXT_STATUS_ATTENTION_STATES: dict[str, frozenset[str]] = {
    "instance": frozenset({"decommissioned"}),
    "floor": frozenset({"missing", "stale", "invalid"}),
    "ledger_mirror": frozenset({"behind", "never_published"}),
    "provider_lane": frozenset({"unavailable"}),
    "procedure_catalog": frozenset({"missing"}),
    "compiler": frozenset({"upgrade_available", "no_upgrade_path"}),
    "line_dispatch": frozenset({"due"}),
    "consumers": frozenset({"lagging", "stalled"}),
    "triggers": frozenset({"unscheduled"}),
}

_NEXT_HEALTH_FACETS: tuple[str, ...] = tuple(_NEXT_STATUS_ATTENTION_STATES)

#: Write tools returning ``WriteOutcome``.
_WRITE_OUTCOME_TOOLS: frozenset[str] = frozenset({"cruxible_write"})

#: Query tools returning ``QueryResultRecord``.
_QUERY_RESULT_TOOLS: frozenset[str] = frozenset({"cruxible_query"})

#: Tools whose ``structuredContent`` is compacted alongside ``content[0].text``.
_COMPACT_STRUCTURED_TOOLS: frozenset[str] = (
    frozenset({"cruxible_next", "cruxible_orient", "cruxible_get"})
    | _WRITE_OUTCOME_TOOLS
    | _QUERY_RESULT_TOOLS
)

#: Required keys in ``OrientResult`` sub-models whose value may validly be ``None``.
_ORIENT_KEEP_NULL_KEYS: frozenset[str] = frozenset({"actor", "at", "generations_behind", "member"})

#: Optional list keys in ``OrientResult`` sub-models safe to omit when empty.
_ORIENT_DROP_EMPTY_LIST_KEYS: frozenset[str] = frozenset(
    {
        "absorbable",
        "approvals",
        "edges",
        "ends",
        "keys",
        "member_descriptions",
        "needs_attention",
        "next",
        "nodes",
        "notes",
        "params",
        "pins",
        "refusals",
        "sample_subject_ids",
        "subject_creation",
        "top",
    }
)

#: Required keys in ``GetResult`` sub-models whose value may validly be ``None``.
_GET_KEEP_NULL_KEYS: frozenset[str] = frozenset(
    {
        "else",
        "ends",
        "halt",
        "input",
        "latest_resolution_id",
        "left",
        "member",
        "output",
        "reason",
        "result",
        "right",
        "size",
        "standing_resolution_id",
        "threshold",
        "value",
    }
)

#: Optional list keys in ``GetResult`` sub-models safe to omit when empty.
_GET_DROP_EMPTY_LIST_KEYS: frozenset[str] = frozenset(
    {
        "absorbable",
        "approved_by",
        "children",
        "cited",
        "contenders",
        "evidence_rules",
        "flags",
        "guidance",
        "incomplete_reasons",
        "measurement_reviews",
        "member_descriptions",
        "next",
        "nones",
        "params",
        "pending",
        "pins",
        "prior_refusals",
        "refusals",
        "target_paths",
        "top_refusals",
    }
)

#: Low-level citation detail keys omitted from compact ``cruxible_next`` text.
_CITATION_NOISE_KEYS: frozenset[str] = frozenset(
    {
        "citation_id",
        "expected_commitment_digest",
        "expected_source_digest",
        "observed_window_digest",
        "original_span",
    }
)

#: Repair operations whose ``command`` is fully determined by the item target plus
#: small per-item arguments (``citation`` / ``section``), safe to deduplicate across
#: repeated rows of the same ``(reason, operation, operands_to_add)`` group.
_DEDUP_REPAIR_OPERATIONS: frozenset[str] = frozenset({"cruxible.rebind", "cruxible.claim.retire"})

#: Large accepted write batches hoist ``verdict="supported"`` and collapse ``revises==claim``.
_LARGE_WRITE_CHANGE_THRESHOLD = 10


def _compact_json(value: Any) -> str:
    return compact_json(value)


def _strip_noise(value: Any, *, drop_keys: frozenset[str] = frozenset()) -> Any:
    """Recursively remove format tags, duplicate coordinates, and empty/null noise."""

    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if key in drop_keys or key in {"tag", "accepted_coordinate", "expected_coordinate"}:
                continue
            compacted = _strip_noise(item, drop_keys=drop_keys)
            if compacted is None or compacted == {} or compacted == []:
                continue
            cleaned[key] = compacted
        return cleaned
    if isinstance(value, list):
        return [_strip_noise(item, drop_keys=drop_keys) for item in value]
    return value


def _is_accepted_coordinate(value: Any) -> bool:
    """Whether ``value`` is a 4-hash accepted coordinate object."""

    return (
        isinstance(value, Mapping)
        and isinstance(value.get("git_oid"), str)
        and "semantic_root" in value
        and "generation_root" in value
        and "compiler_digest" in value
    )


def _compact_coordinate(coord: Any) -> Any:
    if isinstance(coord, Mapping) and isinstance(coord.get("git_oid"), str):
        out: dict[str, Any] = {"git_oid": coord["git_oid"][:12]}
        if isinstance(coord.get("generation"), int):
            out["generation"] = coord["generation"]
        return out
    return _strip_noise(coord)


def _compact_freeform(value: Any) -> Any:
    """Recursively compact free-form dicts: drop tags, nulls/empties, and 4-hash coords."""

    if _is_accepted_coordinate(value):
        return _compact_coordinate(value)
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if key == "tag":
                continue
            compacted = _compact_freeform(item)
            if compacted is None or compacted == {} or compacted == []:
                continue
            cleaned[key] = compacted
        return cleaned
    if isinstance(value, list):
        return [_compact_freeform(item) for item in value]
    return value


def _compact_typed(
    value: Any,
    *,
    keep_null_keys: frozenset[str],
    drop_empty_list_keys: frozenset[str],
) -> Any:
    """Strip tags, compact 4-hash coordinates, and omit optional null/empty fields."""

    if _is_accepted_coordinate(value):
        return _compact_coordinate(value)
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if key == "tag":
                continue
            if item is None and key not in keep_null_keys:
                continue
            compacted = _compact_typed(
                item,
                keep_null_keys=keep_null_keys,
                drop_empty_list_keys=drop_empty_list_keys,
            )
            if compacted == [] and key in drop_empty_list_keys:
                continue
            cleaned[key] = compacted
        return cleaned
    if isinstance(value, list):
        return [
            _compact_typed(
                item,
                keep_null_keys=keep_null_keys,
                drop_empty_list_keys=drop_empty_list_keys,
            )
            for item in value
        ]
    return value


def _compact_logical_source(source: Any) -> Any:
    if isinstance(source, Mapping):
        identity = source.get("identity")
        plane = source.get("plane")
        if isinstance(identity, str) and isinstance(plane, str):
            return f"{plane}:{identity}"
        if isinstance(identity, str):
            return identity
    return source


def _compact_stale_inputs(entries: Any) -> Any:
    if not isinstance(entries, list):
        return _strip_noise(entries)
    out: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        compact: dict[str, Any] = {}
        for key in ("source_claim_identity", "impact_reasons", "subject_end"):
            val = entry.get(key)
            if val is not None and val != [] and val != {}:
                compact[key] = val
        if entry.get("lineage_complete") is False:
            compact["lineage_complete"] = False
        if compact:
            out.append(compact)
    return out


def _compact_next_detail(
    detail: Any,
    *,
    reason: str | None,
    subject_identity: str | None,
) -> dict[str, Any]:
    if not isinstance(detail, Mapping):
        return {}
    is_citation = reason in {"citation_drifted", "citation_source_unobserved"}
    out: dict[str, Any] = {}
    for key, val in detail.items():
        if key in {"tag", "accepted_coordinate", "expected_coordinate"}:
            continue
        if key == "accepted_claim_identity" and val == subject_identity:
            continue
        if is_citation and key in _CITATION_NOISE_KEYS:
            continue
        if is_citation and key == "exact_occurrence_count":
            spans = detail.get("exact_occurrence_spans")
            if val == 0 and not spans:
                continue
        if key == "logical_source":
            flattened = _compact_logical_source(val)
            if flattened is not None and flattened != "":
                out[key] = flattened
            continue
        if key == "stale_inputs":
            compacted_inputs = _compact_stale_inputs(val)
            if compacted_inputs:
                out[key] = compacted_inputs
            continue
        compacted = _strip_noise(val)
        if compacted is None or compacted == {} or compacted == []:
            continue
        out[key] = compacted
    return out


def _strip_nulls_and_tags(value: Any) -> Any:
    """Drop format ``tag`` and ``None`` keys while preserving required empty containers."""

    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if key == "tag" or item is None:
                continue
            cleaned[key] = _strip_nulls_and_tags(item)
        return cleaned
    if isinstance(value, list):
        return [_strip_nulls_and_tags(item) for item in value]
    return value


def _compact_next_repair_requirement(req: Any) -> dict[str, Any] | None:
    if not isinstance(req, Mapping):
        return None
    cleaned = _strip_nulls_and_tags(req)
    return cleaned if isinstance(cleaned, dict) and cleaned else None


def _compact_single_repair(
    repair: Mapping[str, Any],
    *,
    subject_identity: str | None,
    reason: str | None,
    seen_templates: set[tuple[str, str, tuple[str, ...]]] | None,
    is_alternative: bool = False,
) -> dict[str, Any]:
    operation = str(repair.get("operation", ""))
    operands_raw = repair.get("operands_to_add")
    operands = (
        tuple(str(item) for item in operands_raw) if isinstance(operands_raw, list | tuple) else ()
    )
    command = repair.get("command")
    arguments = repair.get("arguments")
    args_map = arguments if isinstance(arguments, Mapping) else {}

    dedup_key = (reason or "", operation, operands)
    can_dedup_op = operation in _DEDUP_REPAIR_OPERATIONS or (
        reason == "citation_source_unobserved" and operation == "cruxible.set"
    )
    dedup_hit = (
        not is_alternative
        and seen_templates is not None
        and can_dedup_op
        and isinstance(command, str)
        and dedup_key in seen_templates
    )

    out: dict[str, Any] = {}
    if operation:
        out["operation"] = operation

    if dedup_hit:
        # Preserve only the per-item varying operands (citation/section) that
        # distinguish this row from the first row's runnable command template.
        compact_args: dict[str, Any] = {}
        citation = args_map.get("citation")
        if isinstance(citation, str) and citation:
            compact_args["citation"] = citation
        section = args_map.get("section")
        if isinstance(section, list) and section:
            compact_args["section"] = section
        if compact_args:
            out["arguments"] = compact_args
        return out

    if not is_alternative and seen_templates is not None and isinstance(command, str):
        seen_templates.add(dedup_key)

    target = repair.get("target")
    if isinstance(target, str) and target and target != subject_identity:
        out["target"] = target

    if operation == "cruxible.rebind":
        citation = args_map.get("citation")
        if isinstance(citation, str) and citation:
            out["arguments"] = {"citation": citation}

    if isinstance(command, str) and command:
        out["command"] = command
    else:
        required_change = repair.get("required_change")
        if isinstance(required_change, str) and required_change:
            out["required_change"] = required_change
        compact_args = _strip_noise(args_map)
        if isinstance(compact_args, dict) and compact_args:
            out["arguments"] = compact_args

    if operands:
        out["operands_to_add"] = list(operands)

    if not is_alternative:
        alternatives = repair.get("alternatives")
        if isinstance(alternatives, list) and alternatives:
            if reason == "citation_drifted":
                # Every drifted row offers the same set/retire fallback operations;
                # name the operations once without duplicating 1.6 KB of boilerplate.
                ops = [
                    {"operation": str(alt["operation"])}
                    for alt in alternatives
                    if isinstance(alt, Mapping) and isinstance(alt.get("operation"), str)
                ]
                if ops:
                    out["alternatives"] = ops
            elif reason == "claim_dependency_stale":
                get_alts = [
                    alt
                    for alt in alternatives
                    if isinstance(alt, Mapping) and alt.get("operation") == "cruxible.get"
                ]
                other_alts = [
                    alt
                    for alt in alternatives
                    if isinstance(alt, Mapping) and alt.get("operation") != "cruxible.get"
                ]
                if len(get_alts) > 1:
                    # Multi-source stale rows already list every source claim in
                    # detail.stale_inputs; avoid repeating N cruxible_get commands
                    # while keeping non-get alternatives (such as retire).
                    compacted_others = [
                        _compact_single_repair(
                            alt,
                            subject_identity=subject_identity,
                            reason=reason,
                            seen_templates=None,
                            is_alternative=True,
                        )
                        for alt in other_alts
                    ]
                    out["alternatives"] = [{"operation": "cruxible.get"}, *compacted_others]
                else:
                    compact_alts = [
                        _compact_single_repair(
                            alt,
                            subject_identity=subject_identity,
                            reason=reason,
                            seen_templates=None,
                            is_alternative=True,
                        )
                        for alt in alternatives
                        if isinstance(alt, Mapping)
                    ]
                    if compact_alts:
                        out["alternatives"] = compact_alts
            else:
                compact_alts = [
                    _compact_single_repair(
                        alt,
                        subject_identity=subject_identity,
                        reason=reason,
                        seen_templates=None,
                        is_alternative=True,
                    )
                    for alt in alternatives
                    if isinstance(alt, Mapping)
                ]
                if compact_alts:
                    out["alternatives"] = compact_alts
    return out


def _extract_subject_field_from_repair(repair: Any) -> tuple[str | None, str | None]:
    """Pull ``(subject, field)`` from repair alternatives when present on claim rows."""

    if not isinstance(repair, Mapping):
        return None, None
    candidates: list[Mapping[str, Any]] = [repair]
    alternatives = repair.get("alternatives")
    if isinstance(alternatives, list):
        candidates.extend(alt for alt in alternatives if isinstance(alt, Mapping))
    for candidate in candidates:
        args = candidate.get("arguments")
        if not isinstance(args, Mapping):
            continue
        subj = args.get("subject")
        fld = args.get("field")
        if isinstance(subj, str) and subj and isinstance(fld, str) and fld:
            return subj, fld
    return None, None


def _format_subject_field_ref(subject: str, field: str) -> str:
    """Format ``kind/id`` + predicate/field as compact ``kind/id#leaf``."""

    kind = subject.split("/", 1)[0] if "/" in subject else ""
    prefix = f"{kind}." if kind else ""
    leaf = field[len(prefix) :] if prefix and field.startswith(prefix) else field
    return f"{subject}#{leaf}"


def _compact_next_item(
    item: Mapping[str, Any],
    *,
    is_delta: bool,
    seen_templates: set[tuple[str, str, tuple[str, ...]]],
    parent_source_id: str | None = None,
    parent_severity: str | None = None,
    parent_reason: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if item.get("lease") is not None:
        out["lease"] = item["lease"]
    if isinstance(item.get("item_id"), str):
        out["item_id"] = item["item_id"]
    severity = item.get("severity")
    if isinstance(severity, str) and severity != parent_severity:
        out["severity"] = severity
    reason = item.get("reason")
    if isinstance(reason, str) and reason != parent_reason:
        out["reason"] = reason
    subject_identity = item.get("subject_identity")
    if isinstance(subject_identity, str):
        out["subject_identity"] = subject_identity

    detail = item.get("detail")
    citation_id = detail.get("citation_id") if isinstance(detail, Mapping) else None
    repair = item.get("repair")
    subj: str | None = None
    fld: str | None = None
    if reason in {"citation_drifted", "citation_source_unobserved"}:
        subj, fld = _extract_subject_field_from_repair(repair)

    compact_detail = _compact_next_detail(
        detail,
        reason=reason if isinstance(reason, str) else None,
        subject_identity=subject_identity if isinstance(subject_identity, str) else None,
    )
    if parent_source_id is not None and compact_detail.get("source_id") == parent_source_id:
        compact_detail.pop("source_id", None)
    if subj is not None and fld is not None:
        field_ref = _format_subject_field_ref(subj, fld)
        if field_ref != subject_identity:
            compact_detail["field_ref"] = field_ref
        if compact_detail.get("predicate") == fld:
            compact_detail.pop("predicate", None)

    findings = item.get("findings")
    finding_subjects = {
        str(finding.get("subject_identity"))
        for finding in (findings if isinstance(findings, list) else ())
        if isinstance(finding, Mapping) and isinstance(finding.get("subject_identity"), str)
    }
    stale_raw = compact_detail.get("stale_inputs")
    stale_sources = {
        str(entry.get("source_claim_identity"))
        for entry in (stale_raw if isinstance(stale_raw, list) else ())
        if isinstance(entry, Mapping) and isinstance(entry.get("source_claim_identity"), str)
    }

    related = item.get("related_identities")
    if isinstance(related, list) and related:
        # Drop citation hashes, child finding subjects, stale_inputs sources,
        # and subjects/<subj>.json already represented in detail/findings.
        subject_path = f"subjects/{subj}.json" if subj is not None else None
        is_citation = reason in {"citation_drifted", "citation_source_unobserved"}
        filtered = [
            ident
            for ident in related
            if not (
                is_citation
                and isinstance(ident, str)
                and (
                    ident.startswith("sha256:")
                    or (citation_id is not None and ident == citation_id)
                )
            )
            and not (subject_path is not None and ident == subject_path)
            and ident not in finding_subjects
            and ident not in stale_sources
        ]
        if filtered:
            out["related_identities"] = filtered

    if compact_detail:
        out["detail"] = compact_detail

    if isinstance(repair, Mapping):
        compact_repair = _compact_single_repair(
            repair,
            subject_identity=subject_identity if isinstance(subject_identity, str) else None,
            reason=reason if isinstance(reason, str) else None,
            seen_templates=seen_templates,
        )
        if compact_repair:
            out["repair"] = compact_repair
            # The first template spells out ordinary changed-citation drift.
            # Subsequent rows already say citation_drifted. Keep exceptional
            # drift states, the locator and each actionable item_id.
            if (
                reason == "citation_drifted"
                and "command" not in compact_repair
                and "command" in repair
                and compact_detail.get("drift_state") == "changed"
            ):
                compact_detail.pop("drift_state")

    req = _compact_next_repair_requirement(item.get("repair_requires"))
    if req is not None:
        out["repair_requires"] = req

    if isinstance(findings, list) and findings:
        child_parent_source = (
            compact_detail.get("source_id")
            if isinstance(compact_detail.get("source_id"), str)
            else parent_source_id
        )
        out["findings"] = [
            _compact_next_item(
                finding,
                is_delta=False,
                seen_templates=seen_templates,
                parent_source_id=child_parent_source,
                parent_severity=severity if isinstance(severity, str) else parent_severity,
                parent_reason=reason if isinstance(reason, str) else parent_reason,
            )
            for finding in findings
            if isinstance(finding, Mapping)
        ]

    since = item.get("since")
    if isinstance(since, str) and since:
        out["since"] = since
    return out


def _facet_needs_attention(facet: str, health: Mapping[str, Any]) -> bool:
    state = health.get("state")
    if isinstance(state, str) and state in _NEXT_STATUS_ATTENTION_STATES[facet]:
        return True
    if health.get("repair") is not None:
        return True
    if health.get("repair_hidden") is True or health.get("repair_requires") is not None:
        return True
    if facet == "consumers":
        detail = health.get("detail")
        if isinstance(detail, Mapping):
            arms = detail.get("line_enablements")
            if isinstance(arms, Mapping) and (arms.get("stalled") or arms.get("stopped")):
                return True
    return False


def _compact_next_health(health: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    state = health.get("state")
    if isinstance(state, str):
        out["state"] = state
    detail = _strip_noise(health.get("detail"))
    if isinstance(detail, dict) and detail:
        out["detail"] = detail
    repair = health.get("repair")
    if isinstance(repair, Mapping):
        compact_repair = _compact_single_repair(
            repair,
            subject_identity=None,
            reason=None,
            seen_templates=None,
        )
        if compact_repair:
            out["repair"] = compact_repair
    if health.get("repair_hidden") is True:
        out["repair_hidden"] = True
    req = _compact_next_repair_requirement(health.get("repair_requires"))
    if req is not None:
        out["repair_requires"] = req
    return out


def _compact_next_status(status: Any) -> dict[str, Any] | None:
    if not isinstance(status, Mapping):
        return None
    out: dict[str, Any] = {}
    if status.get("blocking") is True:
        out["blocking"] = True
    held = status.get("held")
    if isinstance(held, int) and held > 0:
        out["held"] = held
    prior = status.get("prior_refusal_coverage")
    if prior is not None:
        cleaned_prior = _strip_nulls_and_tags(prior)
        if cleaned_prior:
            out["prior_refusal_coverage"] = cleaned_prior
    for facet in _NEXT_HEALTH_FACETS:
        health = status.get(facet)
        if isinstance(health, Mapping) and _facet_needs_attention(facet, health):
            out[facet] = _compact_next_health(health)
    return out or None


def _compact_next_result(payload: Mapping[str, Any]) -> dict[str, Any]:
    is_delta = payload.get("delta_since") is not None
    out: dict[str, Any] = {
        "coordinate": _compact_coordinate(payload.get("coordinate")),
        "total_items": payload.get("total_items", 0),
    }
    if payload.get("leased_count"):
        out["leased_count"] = payload["leased_count"]
    if payload.get("next_cursor") is not None:
        out["next_cursor"] = payload["next_cursor"]
    if payload.get("result_digest") is not None:
        out["result_digest"] = payload["result_digest"]
    if is_delta:
        out["delta_since"] = payload["delta_since"]
        removed = payload.get("removed_item_ids")
        if isinstance(removed, list) and removed:
            out["removed_item_ids"] = removed
    unobserved = payload.get("unobserved_domains")
    if isinstance(unobserved, list) and unobserved:
        out["unobserved_domains"] = unobserved
    compact_status = _compact_next_status(payload.get("status"))
    if compact_status is not None:
        out["status"] = compact_status
    seen_templates: set[tuple[str, str, tuple[str, ...]]] = set()
    raw_items = payload.get("items")
    out["items"] = [
        _compact_next_item(item, is_delta=is_delta, seen_templates=seen_templates)
        for item in (raw_items if isinstance(raw_items, list) else ())
        if isinstance(item, Mapping)
    ]
    return out


def _compact_write_change(
    change: Mapping[str, Any],
    *,
    accepted: bool,
    preview: bool,
    omit_supported_verdict: bool,
    omit_self_revises: bool,
    large_batch: bool,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    op = change.get("op")
    if isinstance(op, str):
        out["op"] = op
    subject = change.get("subject")
    if subject is not None:
        out["subject"] = subject
    resolved = change.get("resolved")
    if resolved is not None and resolved != subject:
        out["resolved"] = resolved
    field = change.get("field")
    if field is not None:
        out["field"] = field
    if "field" not in out and change.get("predicate") is not None:
        out["predicate"] = change["predicate"]

    if not accepted and not preview:
        if change.get("before") is not None:
            out["before"] = change["before"]
        if change.get("after") is not None:
            out["after"] = change["after"]
    elif preview and not large_batch:
        # On small dry-run previews, show prior value only when it changed;
        # ``after`` is omitted because the caller just sent it.
        before = change.get("before")
        if before is not None and before != change.get("after"):
            out["before"] = before

    claim = change.get("claim")
    if isinstance(claim, str):
        out["claim"] = claim
    verdict = change.get("verdict")
    if isinstance(verdict, str) and not (omit_supported_verdict and verdict == "supported"):
        out["verdict"] = verdict
    revises = change.get("revises")
    if isinstance(revises, str) and not (omit_self_revises and revises == claim):
        out["revises"] = revises

    for key in (
        "retired",
        "contenders_created",
        "already_live",
        "note",
        "file",
        "section",
        "about",
    ):
        val = change.get(key)
        if val is None or val == [] or val is False:
            continue
        out[key] = val

    if not large_batch:
        based_on = change.get("based_on")
        if based_on is not None and based_on != []:
            out["based_on"] = based_on

    if not accepted and not preview:
        for key in ("capture", "role"):
            val = change.get(key)
            if val is not None:
                out[key] = val
    return out


def _compact_write_outcome(payload: Mapping[str, Any]) -> dict[str, Any]:
    status = payload.get("status")
    accepted = status == "accepted"
    preview = status in {"would_accept", "would_propose"}
    raw_changes = payload.get("changes")
    changes_list = (
        [ch for ch in raw_changes if isinstance(ch, Mapping)]
        if isinstance(raw_changes, list)
        else []
    )
    large_batch = (accepted or preview) and len(changes_list) > _LARGE_WRITE_CHANGE_THRESHOLD

    out: dict[str, Any] = {}
    if status is not None:
        out["status"] = status
    if payload.get("coordinate") is not None:
        out["coordinate"] = payload["coordinate"]
    if payload.get("base") is not None:
        out["base"] = payload["base"]
    for key in (
        "proposal",
        "approval",
        "blast_radius",
        "catalogued",
        "docs",
        "doc_confirmations",
        "subjects_added",
        "warnings",
        "refusal",
        "hint",
        "next",
    ):
        val = payload.get(key)
        if val is None or val == [] or val == {}:
            continue
        cleaned = _strip_nulls_and_tags(val)
        if cleaned is not None and cleaned != [] and cleaned != {}:
            out[key] = cleaned
    if changes_list:
        out["changes"] = [
            _compact_write_change(
                ch,
                accepted=accepted,
                preview=preview,
                omit_supported_verdict=large_batch,
                omit_self_revises=large_batch,
                large_batch=large_batch,
            )
            for ch in changes_list
        ]
    return out


def _is_truncated_text(value: Any) -> bool:
    return (
        isinstance(value, Mapping)
        and value.get("truncated") is True
        and isinstance(value.get("preview"), str)
        and isinstance(value.get("length"), int)
    )


def _claim_value_matches_scalar(claim_val: Any, row_val: Any) -> bool:
    if claim_val == row_val:
        return True
    if _is_truncated_text(claim_val) and _is_truncated_text(row_val):
        return bool(
            claim_val.get("preview") == row_val.get("preview")
            and claim_val.get("length") == row_val.get("length")
        )
    return False


def _strip_read_whole(value: Any) -> Any:
    if _is_truncated_text(value):
        return {k: v for k, v in value.items() if k != "read_whole"}
    return value


def _compact_query_row_claims(
    claims_map: Mapping[str, Any],
    row: Mapping[str, Any],
) -> dict[str, list[dict[str, Any]]]:
    compact_claims: dict[str, list[dict[str, Any]]] = {}
    for field, entries in claims_map.items():
        if not isinstance(entries, list) or not entries:
            continue
        row_val = row.get(field)
        claim_dicts = [entry for entry in entries if isinstance(entry, Mapping)]
        if not claim_dicts:
            continue
        aligned_list = (
            isinstance(row_val, list)
            and len(row_val) > 1
            and len(claim_dicts) == len(row_val)
            and all(
                _claim_value_matches_scalar(entry.get("value"), cell_val)
                for entry, cell_val in zip(claim_dicts, row_val, strict=True)
            )
        )
        out_entries: list[dict[str, Any]] = []
        for entry in claim_dicts:
            compact_entry: dict[str, Any] = {}
            for key in ("claim", "verdict", "status", "role", "qualifier"):
                val = entry.get(key)
                if val is not None:
                    compact_entry[key] = val
            claim_val = entry.get("value")
            if aligned_list:
                matches_row = True
            elif isinstance(row_val, list):
                matches_row = len(row_val) == 1 and _claim_value_matches_scalar(
                    claim_val, row_val[0]
                )
            else:
                matches_row = _claim_value_matches_scalar(claim_val, row_val)
            if not matches_row and claim_val is not None:
                compact_entry["value"] = _strip_read_whole(claim_val)
            out_entries.append(compact_entry)
        if out_entries:
            compact_claims[field] = out_entries
    return compact_claims


def _compact_query_row(row: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in row.items():
        if key == "claims":
            continue
        if val is None or val == []:
            continue
        out[key] = val
    claims = row.get("claims")
    if isinstance(claims, Mapping) and claims:
        compacted = _compact_query_row_claims(claims, row)
        if compacted:
            out["claims"] = compacted
    return out


def _compact_query_columns(columns: Any) -> list[dict[str, Any]]:
    if not isinstance(columns, list):
        return []
    out: list[dict[str, Any]] = []
    for col in columns:
        if not isinstance(col, Mapping):
            continue
        entry: dict[str, Any] = {}
        for key, val in col.items():
            if val is None:
                continue
            if key == "cardinality" and val == "one":
                continue
            entry[key] = val
        if entry:
            out.append(entry)
    return out


def _compact_query_receipt(receipt: Any) -> dict[str, Any] | None:
    if not isinstance(receipt, Mapping):
        return None
    out: dict[str, Any] = {}
    if receipt.get("mode") is not None:
        out["mode"] = receipt["mode"]
    if receipt.get("replay") is not None:
        out["coordinate"] = _strip_nulls_and_tags(receipt.get("coordinate"))
        out["spec_digest"] = receipt.get("spec_digest")
        out["evaluation_time"] = receipt.get("evaluation_time")
        out["replay"] = receipt["replay"]
    else:
        if receipt.get("coordinate") is not None:
            out["coordinate"] = _compact_coordinate(receipt["coordinate"])
        if receipt.get("evaluation_time") is not None:
            out["evaluation_time"] = receipt["evaluation_time"]
    return out or None


def _compact_query_result(payload: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if payload.get("kind") is not None:
        out["kind"] = payload["kind"]
    out["columns"] = _compact_query_columns(payload.get("columns"))
    raw_rows = payload.get("rows")
    out["rows"] = [
        _compact_query_row(row)
        for row in (raw_rows if isinstance(raw_rows, list) else ())
        if isinstance(row, Mapping)
    ]
    if payload.get("truncated") is True:
        out["truncated"] = True
    if payload.get("next_cursor") is not None:
        out["next_cursor"] = payload["next_cursor"]
    remaining = payload.get("remaining")
    if isinstance(remaining, int) and remaining > 0:
        out["remaining"] = remaining
    for key in ("capped", "notes"):
        val = payload.get(key)
        if isinstance(val, list) and val:
            out[key] = val
    receipt = _compact_query_receipt(payload.get("receipt"))
    if receipt is not None:
        out["receipt"] = receipt
    return out


def _compact_orient_policy(row: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in row.items():
        if key in {"tag", "declaring_artifact_digest"}:
            continue
        if key == "policy":
            compacted = _compact_freeform(val)
            out["policy"] = compacted if isinstance(compacted, dict) else {}
        elif val is not None:
            out[key] = _compact_typed(
                val,
                keep_null_keys=_ORIENT_KEEP_NULL_KEYS,
                drop_empty_list_keys=_ORIENT_DROP_EMPTY_LIST_KEYS,
            )
    return out


def _compact_orient_result(payload: Mapping[str, Any]) -> dict[str, Any]:
    section = payload.get("section")
    out: dict[str, Any] = {}
    for key, val in payload.items():
        if key == "tag" or val is None:
            continue
        if key == "coordinate":
            out["coordinate"] = _compact_coordinate(val)
            continue
        if key == "truncated" and val is False:
            continue
        if key == "next" and val == []:
            continue
        if key == "queries" and section != "queries" and val == []:
            continue
        if key == "policies" and isinstance(val, list):
            out["policies"] = [
                _compact_orient_policy(row) for row in val if isinstance(row, Mapping)
            ]
            continue
        out[key] = _compact_typed(
            val,
            keep_null_keys=_ORIENT_KEEP_NULL_KEYS,
            drop_empty_list_keys=_ORIENT_DROP_EMPTY_LIST_KEYS,
        )
    return out


def _compact_get_result(payload: Mapping[str, Any]) -> dict[str, Any]:
    is_proof = payload.get("detail") == "proof"
    out: dict[str, Any] = {}
    for key, val in payload.items():
        if key == "tag" or val is None:
            continue
        if key == "coordinate":
            out["coordinate"] = _compact_coordinate(val)
            continue
        if key == "accepted_coordinate":
            if is_proof:
                out["accepted_coordinate"] = val
            continue
        if key == "proof" and is_proof:
            out["proof"] = val
            continue
        if key == "truncated" and val is False:
            continue
        if key == "why" and isinstance(val, Mapping):
            compacted_why = _compact_freeform(val)
            out["why"] = compacted_why if isinstance(compacted_why, dict) else {}
            continue
        if key == "dependents" and isinstance(val, Mapping):
            compacted_deps = _compact_typed(
                val,
                keep_null_keys=_GET_KEEP_NULL_KEYS,
                drop_empty_list_keys=_GET_DROP_EMPTY_LIST_KEYS,
            )
            if isinstance(compacted_deps, dict) and compacted_deps.get("truncated") is False:
                compacted_deps.pop("truncated", None)
            out["dependents"] = compacted_deps
            continue
        out[key] = _compact_typed(
            val,
            keep_null_keys=_GET_KEEP_NULL_KEYS,
            drop_empty_list_keys=_GET_DROP_EMPTY_LIST_KEYS,
        )
    return out


def compact_output_schema(
    tool_name: str,
    schema: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Relax only elided optional keys on advertised MCP output schemas.

    Keeps every tool's ``outputSchema`` object-rooted and strongly typed while
    allowing compacted ``structuredContent`` payloads to omit healthy status
    telemetry, redundant coordinates, repeated repair templates, policy
    artifact digests, and row-duplicated ``QueryClaim.value`` echoes.
    """

    if schema is None:
        return None
    if tool_name == "cruxible_next":
        updated = copy.deepcopy(schema)
        updated["required"] = ["coordinate", "items", "total_items"]
        defs = updated.get("$defs")
        if isinstance(defs, dict):
            if "AcceptedCoordinate" in defs:
                defs["AcceptedCoordinate"]["required"] = ["git_oid"]
            if "NextStatus" in defs:
                defs["NextStatus"]["required"] = []
            if "NextItem" in defs:
                defs["NextItem"]["required"] = ["severity", "reason", "subject_identity"]
            if "NextFinding" in defs:
                defs["NextFinding"]["required"] = ["subject_identity"]
            if "NextRepair" in defs:
                defs["NextRepair"]["required"] = ["operation"]
        return updated
    if tool_name in _QUERY_RESULT_TOOLS:
        updated = copy.deepcopy(schema)
        defs = updated.get("$defs")
        if isinstance(defs, dict):
            if "QueryClaim" in defs and isinstance(defs["QueryClaim"].get("required"), list):
                defs["QueryClaim"]["required"] = [
                    key for key in defs["QueryClaim"]["required"] if key != "value"
                ]
            if "QueryReceipt" in defs:
                defs["QueryReceipt"]["required"] = ["mode", "coordinate", "evaluation_time"]
            if "AcceptedCoordinate" in defs:
                defs["AcceptedCoordinate"]["required"] = ["git_oid"]
        return updated
    if tool_name == "cruxible_orient":
        updated = copy.deepcopy(schema)
        defs = updated.get("$defs")
        if isinstance(defs, dict):
            if "AcceptedCoordinate" in defs:
                defs["AcceptedCoordinate"]["required"] = ["git_oid"]
            if "PolicyInForce" in defs and isinstance(defs["PolicyInForce"].get("required"), list):
                defs["PolicyInForce"]["required"] = [
                    key
                    for key in defs["PolicyInForce"]["required"]
                    if key != "declaring_artifact_digest"
                ]
        return updated
    if tool_name == "cruxible_get":
        updated = copy.deepcopy(schema)
        defs = updated.get("$defs")
        if isinstance(defs, dict):
            if "AcceptedCoordinate" in defs:
                defs["AcceptedCoordinate"]["required"] = ["git_oid"]
        return updated
    return schema


def compact_mcp_payload(tool_name: str, payload: Any) -> Any:
    """Return the compact structured payload for MCP wire responses."""

    if isinstance(payload, Mapping):
        if tool_name == "cruxible_next":
            return _compact_next_result(payload)
        if tool_name in _WRITE_OUTCOME_TOOLS:
            return _compact_write_outcome(payload)
        if tool_name in _QUERY_RESULT_TOOLS:
            return _compact_query_result(payload)
        if tool_name == "cruxible_orient":
            return _compact_orient_result(payload)
        if tool_name == "cruxible_get":
            return _compact_get_result(payload)
    return payload


def render_compact_mcp_text(tool_name: str, payload: Any) -> str:
    """Render one MCP tool payload as compact JSON for ``content[0].text``."""

    return _compact_json(compact_mcp_payload(tool_name, payload))


def compact_tool_result(
    tool_name: str,
    result: Any,
    *,
    wrap_output: bool = False,
) -> Any:
    """Compact MCP tool ``TextContent`` and ``structuredContent`` together.

    For ``cruxible_next``, ``cruxible_write``/``set``/``retire``,
    ``cruxible_query``/``query_spec``, ``cruxible_orient``, and
    ``cruxible_get``, both ``content[0].text`` and ``structuredContent`` carry
    the same schema-valid compact payload so both unstructured MCP hosts and
    MCP 2025-06-18 structured clients (such as Codex) receive the full
    reduction. Other tools compact ``content[0].text`` to single-line JSON
    while preserving ``structuredContent``.
    """

    if not (isinstance(result, tuple) and len(result) == 2):
        return result
    unstructured, structured = result
    if not isinstance(structured, Mapping):
        return result
    if isinstance(unstructured, Sequence) and not all(
        isinstance(block, mcp_types.TextContent) for block in unstructured
    ):
        return result
    payload = structured["result"] if wrap_output and "result" in structured else structured
    compacted = compact_mcp_payload(tool_name, payload)
    rendered = _compact_json(compacted)
    if tool_name in _COMPACT_STRUCTURED_TOOLS:
        out_structured: Any = {"result": compacted} if wrap_output else compacted
        return ([mcp_types.TextContent(type="text", text=rendered)], out_structured)
    return ([mcp_types.TextContent(type="text", text=rendered)], structured)


__all__ = [
    "compact_mcp_payload",
    "compact_output_schema",
    "compact_tool_result",
    "render_compact_mcp_text",
]
