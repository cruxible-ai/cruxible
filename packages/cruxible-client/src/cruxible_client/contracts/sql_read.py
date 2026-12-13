"""Wire contracts for bounded read-only SQL queries over logical projection views."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from cruxible_client.contracts.projection import AcceptedCoordinate

SqlParam = str | int | float | bool | None

SQL_DEFAULT_LIMIT = 200
SQL_MAX_LIMIT = 2000
SQL_DEFAULT_TIMEOUT_MS = 2000
SQL_MAX_TIMEOUT_MS = 5000
SQL_MAX_QUERY_CHARS = 16_384
SQL_MAX_PARAMS = 256
SQL_MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class SqlReadRequest(BaseModel):
    """One bounded read-only ``SELECT`` query against an accepted coordinate's logical views."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sql: str = Field(min_length=1, max_length=SQL_MAX_QUERY_CHARS)
    params: tuple[SqlParam, ...] = Field(default=(), max_length=SQL_MAX_PARAMS)
    limit: int = Field(default=SQL_DEFAULT_LIMIT, ge=1, le=SQL_MAX_LIMIT)
    at: AcceptedCoordinate | str | None = None
    timeout_ms: int = Field(default=SQL_DEFAULT_TIMEOUT_MS, ge=50, le=SQL_MAX_TIMEOUT_MS)


class SqlReadResponse(BaseModel):
    """Bounded result rows from a read-only ``POST /api/v1/{instance_id}/sql`` query."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    coordinate: AcceptedCoordinate
    columns: tuple[str, ...]
    rows: tuple[dict[str, SqlParam], ...]
    row_count: int = Field(ge=0)
    truncated: bool
    redacted_restricted_citations: bool
    notices: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)


__all__ = [
    "SQL_DEFAULT_LIMIT",
    "SQL_DEFAULT_TIMEOUT_MS",
    "SQL_MAX_LIMIT",
    "SQL_MAX_PARAMS",
    "SQL_MAX_QUERY_CHARS",
    "SQL_MAX_RESPONSE_BYTES",
    "SQL_MAX_TIMEOUT_MS",
    "SqlParam",
    "SqlReadRequest",
    "SqlReadResponse",
]
