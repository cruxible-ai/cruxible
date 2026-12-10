"""Zero-dependency limit constants and section literals shared by read contracts and CLI."""

from __future__ import annotations

from typing import Literal, TypeAlias

OrientSection: TypeAlias = Literal[
    "documents",
    "procedures",
    "claim_types",
    "subject_kinds",
    "queries",
    "operations",
    "runs",
    "running",
    "lines",
    "runbooks",
    "captures",
    "capture_contracts",
    "predictions",
    "mandates",
    "principals",
    "policies",
    "generations",
    "graph",
    "pins",
    "activity",
    "sources",
    "contracts",
    "capabilities",
]

ORIENT_DEFAULT_LIMIT = 50
ORIENT_MAX_LIMIT = 500

QUERY_DEFAULT_LIMIT = 50
#: The most rows one page answers; ``next_cursor`` continues the answer.
QUERY_MAX_LIMIT = 500
#: The most rows one compact query answer holds across all of its pages (the
#: client follows ``next_cursor`` to reach it).
QUERY_ANSWER_MAX_RESULTS = 5000

#: Rows per next page when the request names none, and the most one page carries.
NEXT_DEFAULT_LIMIT = 100
NEXT_MAX_LIMIT = 1000
#: Rows per page of the proposal, policies-in-force and curation lists when the
#: request names none, and the most one page carries.
PROPOSAL_LIST_DEFAULT_LIMIT = 50
PROPOSAL_LIST_MAX_LIMIT = 500
CURATION_LIST_DEFAULT_LIMIT = 25
CURATION_LIST_MAX_LIMIT = 200
DUPLICATES_AUDIT_DEFAULT_LIMIT = 25
DUPLICATES_AUDIT_MAX_LIMIT = 200
INBOX_LIST_DEFAULT_LIMIT = 50
INBOX_LIST_MAX_LIMIT = 200
AUDIT_BUDGET_DEFAULT_MAX_ROWS = 100
AUDIT_BUDGET_MIN_MAX_ROWS = 1
AUDIT_BUDGET_MAX_MAX_ROWS = 1_000
AUDIT_BUDGET_DEFAULT_MAX_BYTES = 65_536
AUDIT_BUDGET_MIN_MAX_BYTES = 1_024
AUDIT_BUDGET_MAX_MAX_BYTES = 4_194_304
PRINCIPAL_KEY_ENV = "CRUXIBLE_PRINCIPAL_KEY"

WHERE_SYNTAX = "'f=v', 'f!=v', 'f<v', 'f<=v', 'f>v', 'f>=v', 'f in a,b', 'f exists', 'f~text'"


PROPOSAL_REASON_CODE_HELP = (
    "Optional lowercase kebab-case code, e.g. out-of-scope, stale-evidence, duplicate, "
    "insufficient-evidence, policy-violation, or superseded."
)
