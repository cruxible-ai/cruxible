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

WHERE_SYNTAX = "'f=v', 'f!=v', 'f<v', 'f<=v', 'f>v', 'f>=v', 'f in a,b', 'f exists', 'f~text'"
