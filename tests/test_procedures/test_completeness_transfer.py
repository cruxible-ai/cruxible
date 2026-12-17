"""The completeness law's transfer through calls, extract rows, invoke and repeat.

Every value a sink receives is complete only if everything it was derived
from was. These run served Lines (the real admission, executor and journal)
with a probe sink attached to the executor:

- an extract's ``rows`` view drops invalid fields; a read through it that
  reaches one is incomplete, so ``extract -> rows -> filter -> count ->
  derive`` cannot launder an unreadable status into a complete negative;
- an acquiring call over an incomplete request is incomplete;
- an invoke carries its child's return completeness, recorded in the child's
  completion; a repeat is the AND over the attempts it used.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.procedures.authored import (
    CallStep,
    InboxStep,
    LayoutExtractStep,
    ProjectStep,
)
from cruxible_client.contracts.shapes import Contract, contract_path
from cruxible_client.contracts.shapes import render_contract as render
from cruxible_core.procedures.execution import ProcedureExecutor
from cruxible_core.service.procedures.procedure_runs import (
    LineRunRequest,
    service_run_playbill_line,
)
from tests.support.operation_world import (
    NOW,
    Invoker,
    Operator,
    actor,
    author_line,
    author_procedure,
    operation_build,
    world,
)
from tests.support.procedures import procedure_limits, procedure_spec, ref

# Executor-only fixtures: these tests author Procedure step kinds the template
# closes at authoring (D-R37 h1) to cover their executor handlers (h3).
pytestmark = pytest.mark.executor_only

ENTRY = Contract.model_validate(
    {
        "name": "test.entry",
        "version": 1,
        "fields": {"status": {"type": "enum[open, closed]?"}, "note": {"type": "int?"}},
    }
)
#: One extracted row as it flows: an invalid field is dropped from the row.
ENTRY_VIEW = Contract.model_validate(
    {"name": "test.entry-view", "version": 1, "fields": {"status": "string?", "note": "int?"}}
)


@dataclass(frozen=True)
class _Clock:
    at: datetime

    def now(self) -> datetime:
        return self.at

    def monotonic_ns(self) -> int:
        return time.monotonic_ns()


@pytest.fixture
def sinks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """Attach a probe sink to every executor the served lane builds."""

    seen: list[tuple[str, bool]] = []
    original = ProcedureExecutor.__init__

    def attached(self: ProcedureExecutor, *args: Any, **kwargs: Any) -> None:
        kwargs["completeness_probe"] = lambda node_id, complete: seen.append((node_id, complete))
        original(self, *args, **kwargs)

    monkeypatch.setattr(ProcedureExecutor, "__init__", attached)
    return seen


def _run(instance: Any, line: str, *, invoker: Invoker | None = None, root: Path | None = None):  # type: ignore[no-untyped-def]
    from cruxible_core.documents.workspace_file import WorkspaceFileReader
    from cruxible_core.runtime.provider_runtime import ProviderRuntimeOperator

    operator: Any = (
        Operator(invoker or Invoker())
        if root is None
        else ProviderRuntimeOperator(root.parent / "state")
    )
    return service_run_playbill_line(
        instance,
        path_identity_digest=line,
        request=LineRunRequest(line=line),
        actor_context=actor(),
        caller_rung=2,
        daemon_clock=_Clock(NOW),
        provider_runtime_operator=operator,
        **(
            {}
            if root is None
            else {
                "workspace_file_reader": WorkspaceFileReader(
                    instance_id=instance.descriptor.instance_id,
                    operating_profile="local",
                    attached_roots=(root,),
                    managed_roots=(instance.root,),
                )
            }
        ),
    )


# --- extract rows -------------------------------------------------------------

_READ = {"logical_source": "commerce.production.orders"}
_SLOT = {"capability": "workspace.file@1"}


def _workspace_world(tmp_path: Path, documents: dict[str, object]) -> tuple[Any, Path]:
    from cruxible_client.contracts.captures import capture_contract_path, render_capture_contract
    from tests.core_support._identity_support import accept_tree
    from tests.core_support._light_capture_support import file_contract

    instance = world(tmp_path, operation_build())
    root = tmp_path / "workspace"
    (root / "data").mkdir(parents=True, exist_ok=True)
    for name, document in documents.items():
        (root / "data" / name).write_text(json.dumps(document))
    from tests.support.layouts import record_set, with_layout

    def entries(count_at: str | None) -> dict[str, Any]:
        return record_set(
            at="/entries/*",
            row=f"{ENTRY.name}@{ENTRY.version}",
            key={"id": {"at": "id"}},
            fields={"status": {"at": "status"}, "note": {"at": "note"}},
            count_at=count_at,
        )

    capture = with_layout(
        file_contract(),
        {"entries": entries(None), "entries_counted": entries("/count")},
        {"next": {"at": "/next", "presence": "required"}},
    )
    accept_tree(
        instance,
        {
            capture_contract_path(capture.identity.name): render_capture_contract(capture),
            contract_path(ENTRY.name, ENTRY.version): render(ENTRY),
            contract_path(ENTRY_VIEW.name, ENTRY_VIEW.version): render(ENTRY_VIEW),
        },
        name="capture-and-row",
    )
    return instance, root


def _entries(
    capture: str, *, node_id: str = "entries", counted: bool = False, **extra: Any
) -> LayoutExtractStep:
    """The kind's ``entries`` record set (``entries_counted`` when ``counted``)."""

    return LayoutExtractStep(
        extract=node_id,
        capture=ref(capture),
        records="entries_counted" if counted else "entries",
        **extra,
    )


def _row_read(tmp_path: Path, field: str) -> Any:
    document = {"entries": [{"id": "a", "status": "Maybe"}, {"id": "b", "status": "open"}]}
    instance, root = _workspace_world(tmp_path, {"doc.json": document})
    spec = procedure_spec(
        reference_text=True,
        procedure="test.row-read",
        input={},
        output={"row": "enum[open, closed]" if "." in field else "test.entry@1"},
        slots={"read": _SLOT},
        steps=[
            CallStep(
                call="doc",
                captures={"capture": "test.orders-v1"},
                slot="read",
                input={**_READ, "relative_path": "data/doc.json"},
            ),
            _entries("$steps.doc.capture"),
            ProjectStep(
                project="out",
                fields={"row": f"$steps.entries.rows.{field}"},
                output={"row": "enum[open, closed]" if "." in field else "test.entry@1"},
            ),
        ],
        returns="out",
        hard_caps=procedure_limits(provider_calls=1, capture_bytes=65536),
    )
    author_procedure(instance, spec)
    author_line(instance, name="test.row-line", procedure="test.row-read", parameters={})
    return _run(instance, "test.row-line", root=root)


@pytest.mark.parametrize(("row", "complete"), [("0", False), ("1", True)])
def test_a_row_read_is_incomplete_exactly_when_it_reaches_a_dropped_field(
    tmp_path: Path, sinks: list[tuple[str, bool]], row: str, complete: bool
) -> None:
    state = _row_read(tmp_path, row)

    assert state.status == "succeeded", state.terminal
    assert sinks == [("out", complete)]


def test_a_dropped_field_read_by_name_refuses_rather_than_reading_absence(
    tmp_path: Path, sinks: list[tuple[str, bool]]
) -> None:
    state = _row_read(tmp_path, "0.status")

    assert state.status == "node_refused"
    assert state.terminal.code == "runtime_reference_unresolved"
    assert sinks == []


# --- acquiring calls ----------------------------------------------------------


@pytest.mark.parametrize(("stated", "complete"), [(1, True), (5, False)])
def test_an_acquiring_call_over_an_incomplete_request_is_incomplete(
    tmp_path: Path, sinks: list[tuple[str, bool]], stated: int, complete: bool
) -> None:
    """F4: the second read's path comes from an extract whose stated count may not hold."""

    index = {"count": stated, "next": "data/doc.json", "entries": [{"id": "a", "status": "open"}]}
    document = {"entries": [{"id": "b", "status": "open"}]}
    instance, root = _workspace_world(tmp_path, {"index.json": index, "doc.json": document})
    spec = procedure_spec(
        reference_text=True,
        procedure="test.chained",
        input={},
        output={"status": {"type": "string", "optional": True}},
        slots={"first": _SLOT, "second": _SLOT},
        steps=[
            CallStep(
                call="index",
                captures={"capture": "test.orders-v1"},
                slot="first",
                input={**_READ, "relative_path": "data/index.json"},
            ),
            _entries(
                "$steps.index.capture",
                node_id="listing",
                counted=True,
                header=("next",),
            ),
            CallStep(
                call="doc",
                captures={"capture": "test.orders-v1"},
                slot="second",
                input={**_READ, "relative_path": "$steps.listing.header.next.value"},
            ),
            _entries("$steps.doc.capture"),
            ProjectStep(
                project="out",
                fields={"status": "$steps.entries.rows.0.status"},
                output={"status": {"type": "string", "optional": True}},
            ),
        ],
        returns="out",
        hard_caps=procedure_limits(provider_calls=2, capture_bytes=65536),
    )
    author_procedure(instance, spec)
    author_line(instance, name="test.chained-line", procedure="test.chained", parameters={})

    state = _run(instance, "test.chained-line", root=root)

    assert state.status == "succeeded", state.terminal
    assert state.result == {"status": "open"}
    assert sinks == [("out", complete)]


@pytest.mark.parametrize(("status", "complete"), [("Maybe", False), ("open", True)])
def test_an_inbox_item_reading_an_invalid_field_reaches_its_sink_incomplete(
    tmp_path: Path, sinks: list[tuple[str, bool]], status: str, complete: bool
) -> None:
    """F13 with F3: a typed inbox item never carries an unreadable value as absence."""

    status_item = Contract.model_validate(
        {
            "name": "test.status-item",
            "version": 1,
            "fields": {"id": {"type": "string"}, "status": {"type": "string?"}},
        }
    )
    document = {"entries": [{"id": "a", "status": status}]}
    instance, root = _workspace_world(tmp_path, {"doc.json": document})
    from tests.core_support._identity_support import accept_tree
    from tests.support.inbox import contract_members

    accept_tree(instance, contract_members(status_item), name="status-item")
    spec = procedure_spec(
        reference_text=True,
        procedure="test.inbox-statuses",
        input={},
        output={"posted": "int"},
        slots={"read": _SLOT},
        steps=[
            CallStep(
                call="doc",
                captures={"capture": "test.orders-v1"},
                slot="read",
                input={**_READ, "relative_path": "data/doc.json"},
            ),
            _entries("$steps.doc.capture"),
            ProjectStep(project="out", fields={"posted": 1}),
            InboxStep(
                inbox="test.status-item@1",
                for_each=ref("$steps.entries.records"),
                fields={"id": "$item.key.id", "status": "$item.fields.status"},
            ),
        ],
        returns="out",
        hard_caps=procedure_limits(provider_calls=1, capture_bytes=65536),
    )
    author_procedure(instance, spec)
    author_line(
        instance,
        name="test.inbox-line",
        procedure="test.inbox-statuses",
        parameters={},
        max_authority="observe",
    )

    state = _run(instance, "test.inbox-line", root=root)

    assert state.status == "succeeded", state.terminal
    inbox_sinks = [complete_ for node_id, complete_ in sinks if node_id != "out"]
    assert inbox_sinks == [complete]
