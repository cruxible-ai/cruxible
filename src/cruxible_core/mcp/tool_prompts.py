"""Reviewed intent descriptions for the Cruxible MCP surface."""

from __future__ import annotations

from cruxible_client.contracts._read_limits import PROPOSAL_REASON_CODE_HELP
from cruxible_core.errors import ConfigError

TOOL_DESCRIPTIONS: dict[str, str] = {
    "cruxible_server_info": ("Adapter and daemon versions with state, auth, and host metadata."),
    "cruxible_proposal_review": (
        "Review a candidate and diff. evidence_only hides rationale and self-source text."
    ),
    "cruxible_proposal_approve": (
        "Use after review to approve a proposal with a local key (CRUXIBLE_PRINCIPAL_KEY or "
        "CRUXIBLE_MCP_KEY_DIR, with CRUXIBLE_PRINCIPAL_ID naming who acts; else the folder "
        "owner's); it challenges, signs and submits in one call. The approval "
        "that completes the candidate also activates it when your tier may; hold=true "
        "signs only. Pass the reviewed candidate_digest to bind it to what you read."
    ),
    "cruxible_proposal_activate": (
        "Activate an admitted candidate once all required approvals are in, even if none "
        "are required."
    ),
    "cruxible_orient": (
        "Use first for Subject counts by kind, predicates (type, enum members, accepted "
        "evidence), artifact counts, named queries, Claims by status, authoring access, "
        "issues and runnable next calls. Pass kind for full details and sample Subject IDs "
        "or section to page one family."
    ),
    "cruxible_whoami": (
        "Show the active instance, your identity, authoring access and any needed repair."
    ),
    "cruxible_proposal_list": (
        "List open proposals or terminal outcomes (default limit 50). Pass next_cursor "
        "as cursor to continue."
    ),
    "cruxible_proposal_withdraw": (
        "Use when an open proposal can never be activated and should leave the open inventory. "
        f"reason_code: {PROPOSAL_REASON_CODE_HELP}"
    ),
    "cruxible_next_claim": "Reserve a next item until expiry. TTL defaults to instance policy.",
    "cruxible_next_renew": "Extend your active lease. A token guards against reacquisition.",
    "cruxible_next_release": "Release a lease. Only ADMIN can force release.",
    "cruxible_source_capture_landings": "Page one source’s landed Captures, newest first.",
    "cruxible_next": (
        "Rank repairs, conflicts and stale evidence. Pass ref (a Subject kind/id or Claim "
        "CLM-.../kind/id#field) to check one target and scan only its cited files. "
        "include_claimed shows active leases."
    ),
    "cruxible_write": (
        "Write definitions, Claims, and Markdown sections. docs: append/replace heading lists "
        "([] preamble); cite via kind=section or doc id; written after admission."
    ),
    "cruxible_backlinks": (
        "Use to find what points into one thing: ref a Subject (kind/id) for the notes "
        "about it and the workspace sections its Claims cite; a ClaimType or Procedure for "
        "the Documents that guide it; file alone for all live Claims citing that file or "
        "governed source; file and section for the Claims resting on that section. "
        "Section rows say drift: changed_since_cited, unchanged or unknown."
    ),
    "cruxible_get": (
        "Use when you have a reference to one thing (any form ref lists, or Trigger:/"
        "Principal:/Provider:NAME[/BUILD], ApprovalPolicy:instance, "
        "ProcedureRuntimePolicy:instance) and want its values. detail: summary "
        "(default card), evidence, why, history, incoming, runs, backlinks (what points at "
        "a Subject, ClaimType or Procedure), proof (full envelope), body (Document bytes by "
        "range). "
        "A wrong name refuses with the nearest names."
    ),
    "cruxible_query": (
        "Use to answer any question over accepted state in one call. Compact: kind "
        '(e.g. "project.work_item") with where filters such as '
        '{"field": "status", "eq": "ready"}, select, follow and order_by '
        "(-last_changed: newest first); contains alone searches every "
        "Claim value; a definition kind (ClaimType, Procedure, Trigger, Line, SubjectKind, "
        "CaptureContract, ProcedureMandate, QueryDefinition) lists those definitions with "
        "typed columns. Or pass a query name "
        "with params (budgets, receipt=full for its replay receipt). Rows lead with values "
        "and carry flags (stale, contested, contradicted, uncovered, unsure_hold); status "
        "adds overturned, ineligible or retired Claims (retired also lists retired Subjects) "
        "and claims=true names each cell's Claims. "
        "When truncated, pass next_cursor back as cursor. A wrong name refuses with the "
        "nearest valid names."
    ),
    "cruxible_sql": (
        "Run one bounded, CTE-safe read-only SQL SELECT (or WITH ... SELECT) over accepted "
        "logical views: claims, subjects, claim_types, subject_kinds, pins, sources, "
        "capture_contracts, citations (restricted locators redacted unless caller holds "
        "governed_write+), and per-kind views v_<kind>. Pass positional scalar params, "
        "limit (default 200, max 2000), optional at coordinate/generation, and timeout_ms."
    ),
    "cruxible_inbox_ack": (
        "Use when an inbox item needs nothing further from you and no reason is worth recording."
    ),
    "cruxible_inbox_dismiss": (
        "Use when an inbox item needs nothing; the reason is recorded and stays visible if the "
        "same item recurs."
    ),
}


def tool_description(tool_name: str) -> str:
    try:
        return TOOL_DESCRIPTIONS[tool_name]
    except KeyError as exc:
        raise ConfigError(f"MCP tool '{tool_name}' is missing a prompt description") from exc


__all__ = [
    "TOOL_DESCRIPTIONS",
    "tool_description",
]
