"""The workspace files live Lines read, indexed as their definitions are accepted.

A Line whose Procedure reads a workspace file (the built-in ``workspace.file``
read of one path) needs that file there before it can run. This fold keeps,
per live Line, each such input: the path resolved from the Line's parameters,
the parameter it comes from, the author's description of it, and the byte
budget its CaptureContract declares. It also keeps which Lines each live
Runbook names as steps, since a Runbook step runs a Line that need not be
enabled.

The fold reads only accepted version deltas after its cursor: each changed
Line costs its own, its Procedure's, its params Contract's and its
CaptureContract's bytes at that generation; each changed Runbook its own. It
never reads all Lines or any history. ``next`` then stats each indexed input
of an enabled or Runbook-named Line once, with the daemon's own workspace
reader: no workspace scan, no run history. Which Lines are eligible is
read from indexed state first (active enablements, Runbook steps), so a Line
neither enabled nor a Runbook step costs a ``next`` read nothing.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from cruxible_client.contracts.captures import capture_contract_path, parse_capture_contract
from cruxible_client.contracts.procedures.artifacts import (
    parse_procedure,
    procedure_artifact_digest,
    procedure_path,
)
from cruxible_client.contracts.procedures.line_specs import line_identity_digest, line_spec_path
from cruxible_client.contracts.procedures.nodes import ReadNode
from cruxible_client.contracts.runbooks import parse_runbook
from cruxible_client.contracts.shapes import Contract, contract_path_for_identity, parse_contract
from cruxible_client.contracts.sources import (
    SourceRegistration,
    parse_source,
    source_path,
)
from cruxible_core.consumers.protocol import ConsumerHealth, ConsumerWork
from cruxible_core.consumers.state import DisposableState
from cruxible_core.exhaust.line_dispatch import LineDispatchStore, dispatch_root
from cruxible_core.procedures.declared_inputs import declared_inputs, parameter_description
from cruxible_core.providers.automation_carry import parse_carry_line

_STATE = DisposableState(
    "next/line-inputs",
    """
CREATE TABLE progress (singleton INTEGER PRIMARY KEY, generation INTEGER NOT NULL,
 git_oid TEXT NOT NULL DEFAULT '') STRICT;
INSERT INTO progress VALUES(1,0,'');
CREATE TABLE inputs (line TEXT NOT NULL, node_id TEXT NOT NULL, line_id TEXT NOT NULL,
 relative_path TEXT NOT NULL, workspace TEXT, parameter TEXT, description TEXT,
 max_bytes INTEGER, PRIMARY KEY(line,node_id)) STRICT;
CREATE INDEX inputs_by_line_id ON inputs(line_id);
CREATE TABLE runbook_lines (runbook TEXT NOT NULL, line TEXT NOT NULL,
 PRIMARY KEY(runbook,line)) STRICT;
CREATE TABLE runbook_named_lines (line TEXT PRIMARY KEY, runbooks INTEGER NOT NULL
 CHECK(runbooks > 0)) STRICT;
CREATE TABLE line_sources (source_id TEXT NOT NULL, line TEXT NOT NULL,
 PRIMARY KEY(source_id,line)) STRICT;
CREATE INDEX line_sources_by_line ON line_sources(line);
""",
)


@dataclass(frozen=True)
class LineWorkspaceInput:
    """One workspace file a live Line reads, as its accepted definitions declare it."""

    line: str
    node_id: str
    relative_path: str
    workspace: str | None
    parameter: str | None
    description: str | None
    max_bytes: int | None


def _blob(instance: Any, git_oid: str, path: str) -> bytes | None:
    try:
        return instance.blob_at(git_oid, path)  # type: ignore[no-any-return]
    except (KeyError, OSError, ValueError):
        return None


def _source_at(instance: Any, git_oid: str, source_id: str) -> SourceRegistration | None:
    path = source_path(source_id)
    raw = _blob(instance, git_oid, path)
    if raw is None:
        return None
    try:
        return parse_source(raw, path=path)
    except ValueError:
        return None


def _line_inputs(
    instance: Any, git_oid: str, raw: bytes, path: str
) -> tuple[list[tuple[Any, ...]], tuple[str, ...]]:
    """The rows one accepted Line version contributes and its referenced native Source IDs."""

    line = parse_carry_line(raw, path=path)
    if line.lifecycle.state != "live":
        return [], ()
    procedure_bytes = _blob(instance, git_oid, procedure_path(line.procedure.target.name))
    if procedure_bytes is None:
        return [], ()
    procedure = parse_procedure(procedure_bytes, path=procedure_path(line.procedure.target.name))
    if procedure_artifact_digest(procedure).tagged != line.procedure.artifact_digest:
        # Not the version the Line pins: the Line cannot run as accepted here.
        return [], ()
    definition = procedure.definition
    source_ids = tuple(
        sorted(
            {
                node.source_id
                for node in definition.nodes
                if isinstance(node, ReadNode) and node.reads_source and node.source_id is not None
            }
        )
    )
    wanted = [
        item
        for item in declared_inputs(
            definition,
            line,
            sources=lambda sid: _source_at(instance, git_oid, sid),
        )
        if item.kind == "workspace_file" and item.location is not None
    ]
    if not wanted:
        return [], source_ids
    contract: Contract | None = None
    if definition.parameter_contract is not None:
        contract_path = contract_path_for_identity(definition.parameter_contract.target.name)
        contract_bytes = _blob(instance, git_oid, contract_path)
        if contract_bytes is not None:
            contract = parse_contract(contract_bytes, path=contract_path)
    line_id = line_identity_digest(line.identity)
    rows = []
    for item in wanted:
        max_bytes: int | None = None
        if item.capture_contract is not None:
            capture_path = capture_contract_path(item.capture_contract)
            capture_bytes = _blob(instance, git_oid, capture_path)
            if capture_bytes is not None:
                capture = parse_capture_contract(capture_bytes, path=capture_path)
                budget = getattr(capture, "selection_budget", None)
                max_bytes = None if budget is None else budget.max_bytes
        rows.append(
            (
                line.identity.qualified,
                item.node_id,
                line_id,
                item.location,
                item.workspace,
                item.parameter,
                parameter_description(contract, item.parameter),
                max_bytes,
            )
        )
    return rows, source_ids


def _replace_line_inputs(
    connection: Any,
    instance: Any,
    git_oid: str,
    *,
    line_identity: str,
    raw: bytes | None,
    path: str,
) -> None:
    connection.execute("DELETE FROM inputs WHERE line=?", (line_identity,))
    connection.execute("DELETE FROM line_sources WHERE line=?", (line_identity,))
    if raw is None:
        return
    rows, source_ids = _line_inputs(instance, git_oid, raw, path)
    if rows:
        connection.executemany("INSERT OR REPLACE INTO inputs VALUES(?,?,?,?,?,?,?,?)", rows)
    if source_ids:
        connection.executemany(
            "INSERT OR REPLACE INTO line_sources VALUES(?,?)",
            [(source_id, line_identity) for source_id in source_ids],
        )


def _replace_runbook_lines(connection: Any, runbook: str, lines: list[str]) -> None:
    """Swap one Runbook's Line memberships, keeping each named Line's Runbook count.

    Only the changed Runbook's own rows are touched: its old memberships are
    released (a Line no live Runbook names any more leaves the named set) and
    its new ones counted, so the named set stays the distinct Lines live
    Runbooks name, whatever number of Runbooks share them.
    """

    old = [
        str(row[0])
        for row in connection.execute("SELECT line FROM runbook_lines WHERE runbook=?", (runbook,))
    ]
    if old:
        connection.execute("DELETE FROM runbook_lines WHERE runbook=?", (runbook,))
        # Release the last membership first, then decrement the shared ones.
        connection.executemany(
            "DELETE FROM runbook_named_lines WHERE line=? AND runbooks=1",
            [(line,) for line in old],
        )
        connection.executemany(
            "UPDATE runbook_named_lines SET runbooks=runbooks-1 WHERE line=?",
            [(line,) for line in old],
        )
    new = list(dict.fromkeys(lines))
    if new:
        connection.executemany(
            "INSERT INTO runbook_lines VALUES(?,?)", [(runbook, line) for line in new]
        )
        connection.executemany(
            "INSERT INTO runbook_named_lines VALUES(?,1) "
            "ON CONFLICT(line) DO UPDATE SET runbooks=runbooks+1",
            [(line,) for line in new],
        )


def _versions_under(history: Any, sequence: int, prefixes: tuple[str, ...]) -> tuple[Any, ...]:
    if hasattr(history, "versions_at_under"):
        return tuple(history.versions_at_under(sequence, prefixes))
    return tuple(v for v in history.versions_at(sequence) if v.path.startswith(prefixes))


_MAX_REWIND_RETRIES = 16


def catch_up(instance: Any, *, through: int | None = None) -> None:
    """Fold only the Line, Runbook, and Source versions accepted after the persisted cursor."""

    seen_mismatch: tuple[int, str] | None = None
    for _ in range(_MAX_REWIND_RETRIES):
        with instance.accepted_history_reader() as history:
            head = history.sequence
            end = head if through is None else min(through, head)
            end_oid = history.generation(end).git_oid
            with _STATE.open(instance, create=False) as ro:
                if ro is not None:
                    cursor_raw, cursor_oid = ro.execute(
                        "SELECT generation,git_oid FROM progress"
                    ).fetchone()
                    cursor = int(cursor_raw)
                    rewound = cursor > head or (
                        bool(cursor_oid) and history.generation(cursor).git_oid != cursor_oid
                    )
                    if not rewound and cursor >= end:
                        return
                    if rewound and (cursor, cursor_oid) != seen_mismatch:
                        # Revalidate with a fresh history snapshot before assuming rewind:
                        # a concurrent writer may have advanced the instance and projection
                        # after this reader acquired its history snapshot.
                        seen_mismatch = (cursor, cursor_oid)
                        continue
            with _STATE.open(instance) as connection:
                assert connection is not None
                cursor_raw, cursor_oid = connection.execute(
                    "SELECT generation,git_oid FROM progress"
                ).fetchone()
                cursor = int(cursor_raw)
                rewound = cursor > head or (
                    bool(cursor_oid) and history.generation(cursor).git_oid != cursor_oid
                )
                if not rewound and cursor >= end:
                    if not cursor_oid and end == 0:
                        connection.execute(
                            "UPDATE progress SET generation=?,git_oid=?", (0, end_oid)
                        )
                    return
                if rewound:
                    if (cursor, cursor_oid) != seen_mismatch:
                        seen_mismatch = (cursor, cursor_oid)
                        continue
                    for table in ("inputs", "runbook_lines", "runbook_named_lines", "line_sources"):
                        connection.execute(f"DELETE FROM {table}")
                    cursor = 0
                for sequence in range(cursor + 1, end + 1):
                    versions = _versions_under(
                        history, sequence, ("lines/", "runbooks/", "sources/")
                    )
                    if not versions:
                        continue
                    git_oid = history.generation(sequence).git_oid
                    refreshed_lines: set[str] = set()
                    changed_sources: list[str] = []
                    for version in versions:
                        if version.path.startswith("sources/"):
                            changed_sources.append(version.identity.removeprefix("Source:"))
                            continue
                        raw = instance.blob_at(git_oid, version.path)
                        if raw is None:
                            raise ValueError(f"accepted bytes unavailable: {version.identity}")
                        if version.path.startswith("runbooks/"):
                            runbook = parse_runbook(raw, path=version.path)
                            named = (
                                [line.qualified for line in runbook.lines]
                                if runbook.lifecycle.state == "live"
                                else []
                            )
                            _replace_runbook_lines(connection, version.identity, named)
                            continue
                        _replace_line_inputs(
                            connection,
                            instance,
                            git_oid,
                            line_identity=version.identity,
                            raw=raw,
                            path=version.path,
                        )
                        refreshed_lines.add(version.identity)
                    for source_id in dict.fromkeys(changed_sources):
                        affected = [
                            str(row[0])
                            for row in connection.execute(
                                "SELECT line FROM line_sources WHERE source_id=?",
                                (source_id,),
                            ).fetchall()
                        ]
                        for line_identity in affected:
                            if line_identity in refreshed_lines:
                                continue
                            l_path = line_spec_path(line_identity.removeprefix("Line:"))
                            _replace_line_inputs(
                                connection,
                                instance,
                                git_oid,
                                line_identity=line_identity,
                                raw=_blob(instance, git_oid, l_path),
                                path=l_path,
                            )
                            refreshed_lines.add(line_identity)
                connection.execute("UPDATE progress SET generation=?,git_oid=?", (end, end_oid))
                return


_CHUNK = 500
_COLUMNS = "line,node_id,line_id,relative_path,workspace,parameter,description,max_bytes"


def _keyed(connection: Any, column: str, keys: list[str]) -> list[tuple[Any, ...]]:
    """The inputs of the given Lines, one indexed lookup per key, in bounded chunks."""

    rows: list[tuple[Any, ...]] = []
    for start in range(0, len(keys), _CHUNK):
        chunk = keys[start : start + _CHUNK]
        rows.extend(
            connection.execute(
                f"SELECT {_COLUMNS} FROM inputs WHERE {column} IN ({','.join('?' for _ in chunk)})",
                chunk,
            ).fetchall()
        )
    return rows


def needed_workspace_inputs(instance: Any) -> tuple[LineWorkspaceInput, ...]:
    """Each indexed input of a Line that is enabled or a step of a live Runbook.

    Eligible Lines come first, from indexed state: the active enablements (the
    dispatch projection's active-session index) and the Lines live Runbooks
    name (kept by this fold as Runbooks are accepted). Only their inputs are
    then fetched, by key. A Line neither enabled nor a Runbook step costs
    nothing here, however many there are; the work is the eligible Lines,
    in a bounded number of statements.
    """

    catch_up(instance)
    enabled: list[str] = []
    if dispatch_root(instance).exists():
        with LineDispatchStore(instance).locked() as dispatch:
            enabled = sorted(
                {
                    str(row[0])
                    for row in dispatch.execute(
                        "SELECT line_id FROM sessions INDEXED BY active_session WHERE active=1"
                    )
                }
            )
    with _STATE.open(instance, create=False) as connection:
        if connection is None:
            return ()
        named = [str(row[0]) for row in connection.execute("SELECT line FROM runbook_named_lines")]
        rows = {
            (str(row[0]), str(row[1])): row
            for row in (*_keyed(connection, "line", named), *_keyed(connection, "line_id", enabled))
        }
    return tuple(
        LineWorkspaceInput(
            line=str(line),
            node_id=str(node_id),
            relative_path=str(path),
            workspace=None if workspace is None else str(workspace),
            parameter=None if parameter is None else str(parameter),
            description=None if description is None else str(description),
            max_bytes=None if max_bytes is None else int(max_bytes),
        )
        for _key, (
            line,
            node_id,
            _line_id,
            path,
            workspace,
            parameter,
            description,
            max_bytes,
        ) in sorted(rows.items())
    )


class LineInputsPart:
    def match(self, instance: Any, *, now: datetime, daemon_id: str) -> None:
        catch_up(instance)

    def due(self, instance: Any, *, now: datetime) -> Iterable[ConsumerWork]:
        return ()

    def run(self, manager: Any, instance_id: str, work: ConsumerWork, *, now: datetime) -> None:
        return None

    def health(self, instance: Any, *, now: datetime) -> tuple[ConsumerHealth, ...]:
        with _STATE.open(instance, create=False) as connection:
            if connection is None:
                return ()
            (cursor,) = connection.execute("SELECT generation FROM progress").fetchone()
        with instance.accepted_history_reader() as history:
            head = history.sequence
        return (
            ConsumerHealth(
                kind="next",
                consumer_id="consumer:next",
                state="running" if cursor == head else "lagging",
                detail={"generation": cursor},
            ),
        )


_PART = LineInputsPart()
