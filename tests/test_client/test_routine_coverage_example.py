"""Offline regressions for the automate-state routine coverage example and skill guidance.

Extracts the real reducer code from ``skills/automate-state/examples/routine-coverage.md``
and exercises it offline through both ``pipe.test()`` and live ``cx.line(...).run()``
against normal and replayed arrivals, unexpected keys, novel inputs, unmodeled files,
and missing or empty required records, verifying structured holds, retained evidence,
and zero decision writes.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Field, GateOutcome, PipelineTestResult, Subject
from cruxible_client.contracts.captures import parse_capture_envelope
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.runtime import host_api
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from tests.test_server.conftest import playbill_http  # noqa: F401
from tests.test_server.test_playbill_sdk_demo_world import _approve_and_activate
from tests.test_server.test_provider_installation import (  # noqa: F401
    installer_http,
)
from tests.test_server.test_provider_publish import publisher  # noqa: F401

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_PATH = REPO_ROOT / "skills" / "automate-state" / "SKILL.md"
EXAMPLE_PATH = REPO_ROOT / "skills" / "automate-state" / "examples" / "routine-coverage.md"
PLUGIN_SKILL_PATH = REPO_ROOT / "plugins" / "cruxible" / "skills" / "automate-state" / "SKILL.md"
PLUGIN_EXAMPLE_PATH = (
    REPO_ROOT
    / "plugins"
    / "cruxible"
    / "skills"
    / "automate-state"
    / "examples"
    / "routine-coverage.md"
)

_FENCED_PYTHON_RE = re.compile(r"```python\n(.*?)\n```", re.DOTALL)


class CatalogPart(Subject):
    kind: ClassVar[str] = "catalog.part"
    state: Annotated[
        Literal["available", "backordered", "discontinued"],
        Field(role="normative", permitted_roles=("normative", "observation")),
    ]


class SyncPolicy(Subject):
    kind: ClassVar[str] = "catalog.sync_policy"
    paused: bool


def _extract_reducer_source() -> str:
    """Extract the first fenced Python reducer block from the shipped example markdown."""
    text = EXAMPLE_PATH.read_text(encoding="utf-8")
    blocks = _FENCED_PYTHON_RE.findall(text)
    assert len(blocks) >= 2, "expected reducer and pipeline wiring fenced Python blocks"
    source = str(blocks[0]).strip() + "\n"
    ast.parse(source, filename=str(EXAMPLE_PATH))
    assert "def reduce_catalog_batch(" in source
    return source


def _extract_skill_sync_batch_source() -> str:
    """Extract the reducer function definition from the canonical snippet in SKILL.md."""
    text = SKILL_PATH.read_text(encoding="utf-8")
    blocks = _FENCED_PYTHON_RE.findall(text)
    assert blocks, "expected canonical Python snippet in SKILL.md"
    snippet = str(blocks[0])
    # Take everything up to the authoring-script `from schema import SyncPolicy` line.
    reducer_part = snippet.split("\nfrom schema import ", 1)[0].strip() + "\n"
    ast.parse(reducer_part, filename=str(SKILL_PATH))
    assert "def sync_batch(" in reducer_part
    return reducer_part


def _load_source_module(tmp_path: Path, module_name: str, source: str) -> tuple[Path, Any]:
    """Write standalone Python reducer source to a file and import it cleanly."""
    reducer_file = tmp_path / f"{module_name}.py"
    reducer_file.write_text(source, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(module_name, reducer_file)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return reducer_file, module


def _load_example_reducer(tmp_path: Path, module_name: str) -> tuple[Path, Any]:
    """Write the extracted example reducer source to a standalone module and load it."""
    return _load_source_module(tmp_path, module_name, _extract_reducer_source())


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(transport, instance_id=instance_id, workspace=workspace)  # noqa: SLF001


def _batch_payload(
    *,
    batch_id: str = "b-001",
    items: list[dict[str, Any]] | None = None,
    extra_top: dict[str, Any] | None = None,
    schema_version: Any = 1,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": schema_version,
        "batch_id": batch_id,
        "items": (
            [{"id": "part-101", "kind": "standard", "state": "available"}]
            if items is None
            else items
        ),
    }
    if extra_top:
        payload.update(extra_top)
    return payload


def _assert_uncertain_hold(
    outcome: GateOutcome | PipelineTestResult | None,
    *,
    expected_substring: str,
    expected_affected: tuple[str, ...] = (),
) -> None:
    assert outcome is not None
    if isinstance(outcome, PipelineTestResult):
        assert outcome.status == "refused"
        assert outcome.settled is False
        assert outcome.refusal is not None
        assert outcome.refusal.code == "coverage_uncertain"
        assert expected_substring in outcome.refusal.message
        assert outcome.refusal.repair is not None and outcome.refusal.repair.strip()
        assert outcome.refusal.affected_identities == expected_affected
        return
    assert outcome.status == "review_required"
    assert outcome.cause == "declared_domain_refusal"
    assert outcome.code == "coverage_uncertain"
    assert outcome.retryable is False
    assert outcome.written_coordinate is None
    assert outcome.proposal_id is None
    assert outcome.message is not None and expected_substring in outcome.message
    assert outcome.repair is not None and outcome.repair.strip()
    assert outcome.affected_identities == expected_affected


def test_automate_state_skill_and_routine_coverage_example_guardrails(tmp_path: Path) -> None:
    """Skill stays concise, synced with the plugin, and its inline reducer executes fail-closed."""
    import base64
    import hashlib

    from cruxible_provider_runtime import CaptureView, Declined

    def _raw_capture_view(raw: bytes) -> CaptureView:
        return CaptureView(
            {
                "source_identity": "batch-feed",
                "coordinate_type": "workspace.file.v1",
                "coordinate": {"relative_path": "incoming/batch.json"},
                "selector_type": "whole_file.v1",
                "selector": {},
                "replayability": "exact",
                "observed_at": "2026-12-12T00:00:00Z",
                "content_base64": base64.b64encode(raw).decode("ascii"),
                "byte_length": len(raw),
                "bytes_digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
            }
        )

    skill_text = SKILL_PATH.read_text(encoding="utf-8")
    example_text = EXAMPLE_PATH.read_text(encoding="utf-8")

    assert len(skill_text) <= 6_000, f"automate-state/SKILL.md grew to {len(skill_text)} chars"
    assert "(examples/routine-coverage.md)" in skill_text
    assert PLUGIN_SKILL_PATH.read_text(encoding="utf-8") == skill_text
    assert PLUGIN_EXAMPLE_PATH.read_text(encoding="utf-8") == example_text

    # Core concepts present in concise guidance and worked example.
    for token in (
        "files_input",
        "coverage_uncertain",
        "declared_domain_refusal",
        "run_source_captures",
        "written_coordinate",
    ):
        assert token in skill_text, token
        assert token in example_text, token

    # The canonical reducer snippet in SKILL.md must import without NameError and fail closed
    # on absent/non-boolean policy, paused policy, unreadable JSON captures, unexpected keys,
    # and empty/blank records.
    module_name = "automate_state_skill_inline_reducer_mod"
    _path, mod = _load_source_module(tmp_path, module_name, _extract_skill_sync_batch_source())
    try:
        ok_policy = {"subject": "catalog.sync_policy/default", "value": False}
        assert mod.sync_batch({"items": [{"id": "p1"}]}, ok_policy) == [
            {"id": "p1", "state": "available", "tags": []}
        ]

        with pytest.raises(Declined) as paused_exc:
            mod.sync_batch({"items": [{"id": "p1"}]}, {"subject": "s", "value": True})
        assert paused_exc.value.refusal.code == "sync_paused"

        for bad_feed, bad_policy in (
            ({"items": [{"id": "p1"}]}, {}),
            ({"items": [{"id": "p1"}]}, {"value": "no"}),
            (_raw_capture_view(b""), ok_policy),
            (_raw_capture_view(b"{not valid json"), ok_policy),
            ({"items": []}, ok_policy),
            ({"items": [{"id": "p1"}], "extra": 1}, ok_policy),
            ({"items": [{"id": "p1", "extra": 1}]}, ok_policy),
            ({"items": [{"id": "   "}]}, ok_policy),
        ):
            with pytest.raises(Declined) as held_exc:
                mod.sync_batch(bad_feed, bad_policy)
            assert held_exc.value.refusal.code == "coverage_uncertain"
    finally:
        sys.modules.pop(module_name, None)


def test_routine_coverage_example_offline_pipe_test_matrix(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Extracted example reducer handles routine, replayed, and uncertain inputs in pipe.test()."""
    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, workspace)

    with cx.tx(because="Seed catalog schema for routine coverage example") as tx:
        tx.schema(CatalogPart, SyncPolicy)
        tx.put(SyncPolicy(id="default", paused=False))
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    # Generate workspace schema so TYPE_CHECKING PartRow resolves cleanly during pipeline inference.
    schema_path = workspace / ".cruxible" / "schema.py"
    schema_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = cx.stub()
    schema_path.write_text(rendered, encoding="utf-8")
    types_text = getattr(rendered, "types_text", None)
    if isinstance(types_text, str):
        (schema_path.parent / "schema_types.py").write_text(types_text, encoding="utf-8")

    module_name = "routine_coverage_example_local_mod"
    _reducer_file, reducer_mod = _load_example_reducer(tmp_path, module_name)
    try:
        pipe = cx.pipeline(
            "catalog.routine_sync",
            inputs={
                "incoming": cx.files_input(
                    "incoming",
                    glob="incoming/**/*",
                    capture_contract="catalog.incoming_raw",
                    logical_source="catalog.incoming",
                    max_files=20,
                ),
                "policy": cx.state_input(
                    "policy", model=SyncPolicy, field="paused", subject="default"
                ),
            },
            output=CatalogPart.emit(cx),
            fn=reducer_mod.reduce_catalog_batch,
            refusals={
                "automation_paused": "Catalog automation is paused by governed policy.",
                "coverage_uncertain": (
                    "Observed inputs fall outside positively recognized routine coverage."
                ),
            },
        )
        plan = pipe.plan()
        assert plan.procedure_name == "catalog.routine_sync"

        policy_active = {"subject": "catalog.sync_policy/default", "value": False}
        routine_arrival = [{"path": "incoming/batch.json", "body": _batch_payload()}]

        # 1. Normal routine arrival simulates writes cleanly without settling.
        rows1, out1 = pipe.test(incoming=routine_arrival, policy=policy_active)
        assert out1.status == "would_write" and out1.settled is False
        assert rows1 == {"part": [{"id": "part-101", "state": "available"}]}

        # 2. Replayed identical arrival is deterministic and covered.
        rows_replay, out_replay = pipe.test(incoming=routine_arrival, policy=policy_active)
        assert out_replay.status == "would_write" and out_replay.settled is False
        assert rows_replay == rows1

        # 3. Routine replacement update simulates writes cleanly.
        rows_upd, out_upd = pipe.test(
            incoming=[
                {
                    "path": "incoming/batch.json",
                    "body": _batch_payload(
                        batch_id="b-002",
                        items=[
                            {"id": "part-101", "kind": "replacement", "state": "backordered"},
                            {"id": "part-102", "kind": "standard", "state": "discontinued"},
                        ],
                    ),
                }
            ],
            policy=policy_active,
        )
        assert out_upd.status == "would_write" and out_upd.settled is False
        assert rows_upd == {
            "part": [
                {"id": "part-101", "state": "backordered"},
                {"id": "part-102", "state": "discontinued"},
            ]
        }

        # 4. Unexpected top-level key holds with zero rows.
        doc, out = pipe.test(
            incoming=[
                {
                    "path": "incoming/batch.json",
                    "body": _batch_payload(extra_top={"extra_directive": "manual"}),
                }
            ],
            policy=policy_active,
        )
        assert doc is None
        _assert_uncertain_hold(out, expected_substring="extra_directive")

        # 5. Unexpected record-level key holds with zero rows.
        doc, out = pipe.test(
            incoming=[
                {
                    "path": "incoming/batch.json",
                    "body": _batch_payload(
                        items=[
                            {
                                "id": "part-101",
                                "kind": "standard",
                                "state": "available",
                                "manual_override": True,
                            }
                        ]
                    ),
                }
            ],
            policy=policy_active,
        )
        assert doc is None
        _assert_uncertain_hold(out, expected_substring="manual_override")

        # 6. Novel inputs (valid shapes/types outside routine coverage) hold.
        doc, out = pipe.test(
            incoming=[
                {
                    "path": "incoming/batch.json",
                    "body": _batch_payload(
                        items=[
                            {"id": "part-101", "kind": "custom_allocation", "state": "available"}
                        ]
                    ),
                }
            ],
            policy=policy_active,
        )
        assert doc is None
        _assert_uncertain_hold(
            out,
            expected_substring="custom_allocation",
            expected_affected=("catalog.part/part-101",),
        )

        doc, out = pipe.test(
            incoming=[
                {
                    "path": "incoming/batch.json",
                    "body": _batch_payload(
                        items=[{"id": "part-101", "kind": "standard", "state": "recalled"}]
                    ),
                }
            ],
            policy=policy_active,
        )
        assert doc is None
        _assert_uncertain_hold(
            out,
            expected_substring="recalled",
            expected_affected=("catalog.part/part-101",),
        )

        for unsupported_ver in (2, True):
            doc, out = pipe.test(
                incoming=[
                    {
                        "path": "incoming/batch.json",
                        "body": _batch_payload(schema_version=unsupported_ver),
                    }
                ],
                policy=policy_active,
            )
            assert doc is None
            _assert_uncertain_hold(out, expected_substring="schema_version")

        # 7. Unmodeled extra files in the observed set hold before parsing extra files.
        for extra_path in ("incoming/extra.json", "incoming/notes/exception.md"):
            doc, out = pipe.test(
                incoming=[
                    {"path": "incoming/batch.json", "body": _batch_payload()},
                    {"path": extra_path, "body": "unmodeled content"},
                ],
                policy=policy_active,
            )
            assert doc is None
            _assert_uncertain_hold(out, expected_substring=extra_path)

        # 8. Missing or empty required records and missing required file hold.
        doc, out = pipe.test(incoming=[], policy=policy_active)
        assert doc is None
        _assert_uncertain_hold(out, expected_substring="incoming/batch.json")

        doc, out = pipe.test(
            incoming=[{"path": "incoming/batch.json", "body": _batch_payload(items=[])}],
            policy=policy_active,
        )
        assert doc is None
        _assert_uncertain_hold(out, expected_substring="absent or empty")

        missing_items_body = {"schema_version": 1, "batch_id": "b-003"}
        doc, out = pipe.test(
            incoming=[{"path": "incoming/batch.json", "body": missing_items_body}],
            policy=policy_active,
        )
        assert doc is None
        _assert_uncertain_hold(out, expected_substring="items")

        doc, out = pipe.test(
            incoming=[
                {
                    "path": "incoming/batch.json",
                    "body": _batch_payload(items=[{"id": "part-101", "kind": "standard"}]),
                }
            ],
            policy=policy_active,
        )
        assert doc is None
        _assert_uncertain_hold(out, expected_substring="state")

        doc, out = pipe.test(
            incoming=[
                {
                    "path": "incoming/batch.json",
                    "body": _batch_payload(
                        items=[{"id": "   ", "kind": "standard", "state": "available"}]
                    ),
                }
            ],
            policy=policy_active,
        )
        assert doc is None
        _assert_uncertain_hold(out, expected_substring="blank 'id'")

        doc, out = pipe.test(
            incoming=[
                {
                    "path": "incoming/batch.json",
                    "body": _batch_payload(
                        items=[
                            {"id": "part-101", "kind": "standard", "state": "available"},
                            {"id": "part-101", "kind": "replacement", "state": "backordered"},
                        ]
                    ),
                }
            ],
            policy=policy_active,
        )
        assert doc is None
        _assert_uncertain_hold(
            out,
            expected_substring="Duplicate part id",
            expected_affected=("catalog.part/part-101",),
        )

        # 9. Governed pause holds with automation_paused; missing policy holds coverage_uncertain.
        doc, out = pipe.test(
            incoming=routine_arrival,
            policy={"subject": "catalog.sync_policy/default", "value": True},
        )
        assert doc is None
        assert out.status == "refused"
        assert out.settled is False
        assert out.refusal is not None
        assert out.refusal.code == "automation_paused"
        assert out.refusal.message == "Catalog automation is paused by governed policy."
        assert out.refusal.affected_identities == ("catalog.sync_policy/default",)
        assert out.refusal.repair == "Clear catalog.sync_policy/default#paused before re-running."

        doc, out = pipe.test(incoming=routine_arrival, policy={})
        assert doc is None
        _assert_uncertain_hold(out, expected_substring="sync policy")

        # 10. Non-JSON CaptureView holds cleanly instead of crashing with operational_failure.
        class _BadJsonCaptureView:
            coordinate: ClassVar[dict[str, str]] = {"relative_path": "incoming/batch.json"}

            def json(self) -> Any:
                raise ValueError("invalid JSON document")

        doc, out = pipe.test(incoming=[_BadJsonCaptureView()], policy=policy_active)
        assert doc is None
        _assert_uncertain_hold(out, expected_substring="not valid JSON")
    finally:
        sys.modules.pop(module_name, None)


@pytest.mark.parametrize("installer_http", [True], indirect=True)
def test_routine_coverage_example_live_line_settles_replays_and_holds_with_retained_evidence(
    publisher: tuple[Any, CruxibleClient, str, Any, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real live Line running the extracted example settles routine/replayed arrivals and
    holds uncertain coverage with zero decision writes and retained source Captures."""
    http, client, instance_id, reviewer, runtime = publisher
    workspace = tmp_path / "workspace"
    incoming_dir = workspace / "incoming"
    incoming_dir.mkdir(parents=True)
    host_api.attach_workspace(instance_id, str(workspace))
    operator = get_playbill_manager().provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(workspace.resolve()),)}),
    )

    cx = Cruxible._from_client(client, instance_id=instance_id, workspace=workspace)  # noqa: SLF001
    for pending in client.list_proposals(instance_id, status="open").entries:
        _approve_and_activate(http, instance_id, reviewer, pending.proposal_id)

    with cx.tx(because="Register catalog schema and default sync policy", accept="never") as tx:
        tx.schema(CatalogPart, SyncPolicy)
        tx.put(SyncPolicy(id="default", paused=False))
    assert tx.receipt is not None and tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, tx.receipt.proposal_id)
    cx.refresh()

    schema_path = workspace / ".cruxible" / "schema.py"
    schema_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = cx.stub()
    schema_path.write_text(rendered, encoding="utf-8")
    types_text = getattr(rendered, "types_text", None)
    if isinstance(types_text, str):
        (schema_path.parent / "schema_types.py").write_text(types_text, encoding="utf-8")

    module_name = "routine_coverage_example_live_mod"
    reducer_file, reducer_mod = _load_example_reducer(tmp_path, module_name)
    try:
        pipe = cx.pipeline(
            "catalog.routine_sync",
            inputs={
                "incoming": cx.files_input(
                    "incoming",
                    glob="incoming/**/*",
                    capture_contract="catalog.incoming_raw",
                    logical_source="catalog.incoming",
                    max_files=20,
                ),
                "policy": cx.state_input(
                    "policy", model=SyncPolicy, field="paused", subject="default"
                ),
            },
            output=CatalogPart.emit(cx),
            fn=reducer_mod.reduce_catalog_batch,
            refusals={
                "automation_paused": "Catalog automation is paused by governed policy.",
                "coverage_uncertain": (
                    "Observed inputs fall outside positively recognized routine coverage."
                ),
            },
        )
        with cx.tx(because="Stage catalog.routine_sync pipeline", accept="never") as stage_tx:
            stage_tx.stage(pipe)
        assert stage_tx.receipt is not None and stage_tx.receipt.proposal_id is not None
        _approve_and_activate(http, instance_id, reviewer, stage_tx.receipt.proposal_id)
        cx.refresh()

        pub = pipe.publish_provider(reducer_file, runtime_wheel=runtime)
        assert pub.install.proposal_id is not None
        _approve_and_activate(http, instance_id, reviewer, pub.install.proposal_id)
        cx.refresh()

        pipe_at_head = cx.pipeline(
            "catalog.routine_sync",
            inputs={
                "incoming": cx.files_input(
                    "incoming",
                    glob="incoming/**/*",
                    capture_contract="catalog.incoming_raw",
                    logical_source="catalog.incoming",
                    max_files=20,
                ),
                "policy": cx.state_input(
                    "policy", model=SyncPolicy, field="paused", subject="default"
                ),
            },
            output=CatalogPart.emit(cx),
            fn=reducer_mod.reduce_catalog_batch,
            refusals={
                "automation_paused": "Catalog automation is paused by governed policy.",
                "coverage_uncertain": (
                    "Observed inputs fall outside positively recognized routine coverage."
                ),
            },
        )
        with cx.tx(because="Bind settle-mandated catalog.routine_sync Line", accept="never") as btx:
            btx.stage(
                pipe_at_head,
                provider=pub.install.build,
                mandate="settle",
                allow_create=True,
                expires="P30D",
                enable=True,
            )
        assert btx.receipt is not None and btx.receipt.proposal_id is not None
        _approve_and_activate(http, instance_id, reviewer, btx.receipt.proposal_id)
        cx.refresh()

        batch_path = incoming_dir / "batch.json"
        instance = get_playbill_manager().get(instance_id)
        body_access = BodyAccessContext(principal_id="test-verify", can_read_body=True)

        def _assert_retained_evidence(
            run_id: str | None, expected_bytes_by_path: dict[str, bytes]
        ) -> None:
            assert run_id is not None
            caps = cx.run_source_captures(run_id)
            by_path = {c.path: c for c in caps if c.path is not None}
            assert len(by_path) == len(caps)
            assert sorted(by_path) == sorted(expected_bytes_by_path)
            bodies = instance.body_store()
            for rel_path, expected_bytes in expected_bytes_by_path.items():
                cap = by_path[rel_path]
                assert cap.grade == "observed"
                assert cap.byte_length == len(expected_bytes)
                assert cap.contract == "CaptureContract:catalog.incoming_raw"
                env = parse_capture_envelope(bodies.read(cap.digest, access=body_access))
                assert bodies.read(env.commitment.digest, access=body_access) == expected_bytes

        # 1. Normal routine arrival settles cleanly and retains primary source Capture.
        batch_v1_bytes = json.dumps(
            _batch_payload(
                batch_id="b-100",
                items=[
                    {"id": "part-101", "kind": "standard", "state": "available"},
                    {"id": "part-102", "kind": "replacement", "state": "backordered"},
                ],
            )
        ).encode("utf-8")
        batch_path.write_bytes(batch_v1_bytes)

        run1 = cx.line("catalog.routine_sync").run()
        assert run1.succeeded, str(run1.outcome.terminal)
        assert run1.gate_outcome is not None
        assert (run1.gate_outcome.status, run1.gate_outcome.cause) == ("settled", "settled")
        assert run1.gate_outcome.written_coordinate is not None
        cx.refresh()
        assert cx.get(CatalogPart, "part-101").state == "available"
        assert cx.get(CatalogPart, "part-102").state == "backordered"
        _assert_retained_evidence(run1.run_id, {"incoming/batch.json": batch_v1_bytes})
        oid_after_v1 = cx.coordinate.git_oid

        # 2. Replayed identical arrival reports no_changes with zero new generations.
        run2 = cx.line("catalog.routine_sync").run()
        assert run2.succeeded, str(run2.outcome.terminal)
        assert run2.gate_outcome is not None
        assert (run2.gate_outcome.status, run2.gate_outcome.cause) == ("no_changes", "no_changes")
        assert run2.gate_outcome.written_coordinate is None
        cx.refresh()
        assert cx.coordinate.git_oid == oid_after_v1

        # 3. Routine update arrival settles the changed part state cleanly.
        batch_v2_bytes = json.dumps(
            _batch_payload(
                batch_id="b-101",
                items=[
                    {"id": "part-101", "kind": "standard", "state": "available"},
                    {"id": "part-102", "kind": "replacement", "state": "discontinued"},
                ],
            )
        ).encode("utf-8")
        batch_path.write_bytes(batch_v2_bytes)
        run3 = cx.line("catalog.routine_sync").run()
        assert run3.succeeded, str(run3.outcome.terminal)
        assert run3.gate_outcome is not None
        assert (run3.gate_outcome.status, run3.gate_outcome.cause) == ("settled", "settled")
        assert run3.gate_outcome.written_coordinate is not None
        cx.refresh()
        assert cx.get(CatalogPart, "part-102").state == "discontinued"
        settled_oid = cx.coordinate.git_oid
        settled_states = (
            cx.get(CatalogPart, "part-101").state,
            cx.get(CatalogPart, "part-102").state,
        )
        assert settled_states == ("available", "discontinued")

        def _assert_zero_decision_writes() -> None:
            cx.refresh()
            assert cx.coordinate.git_oid == settled_oid
            assert (
                cx.get(CatalogPart, "part-101").state,
                cx.get(CatalogPart, "part-102").state,
            ) == settled_states

        # 4. Unexpected top-level key holds with zero decision writes and retained evidence,
        # even when a routine field in the same payload would otherwise mutate part-101.
        unexpected_key_bytes = json.dumps(
            _batch_payload(
                batch_id="b-102",
                items=[{"id": "part-101", "kind": "standard", "state": "discontinued"}],
                extra_top={"unexpected_directive": "escalate"},
            )
        ).encode("utf-8")
        batch_path.write_bytes(unexpected_key_bytes)
        run4 = cx.line("catalog.routine_sync").run()
        assert run4.status == "node_refused"
        _assert_uncertain_hold(run4.gate_outcome, expected_substring="unexpected_directive")
        _assert_zero_decision_writes()
        _assert_retained_evidence(run4.run_id, {"incoming/batch.json": unexpected_key_bytes})

        # 5. Novel value (valid string shape, outside positively covered routine set) holds
        # with zero decision writes and retained evidence.
        novel_bytes = json.dumps(
            _batch_payload(
                batch_id="b-103",
                items=[{"id": "part-101", "kind": "custom_allocation", "state": "discontinued"}],
            )
        ).encode("utf-8")
        batch_path.write_bytes(novel_bytes)
        run5 = cx.line("catalog.routine_sync").run()
        assert run5.status == "node_refused"
        _assert_uncertain_hold(
            run5.gate_outcome,
            expected_substring="custom_allocation",
            expected_affected=("catalog.part/part-101",),
        )
        _assert_zero_decision_writes()
        _assert_retained_evidence(run5.run_id, {"incoming/batch.json": novel_bytes})

        # 6. Unmodeled nested file alongside a routine batch holds with zero decision writes
        # and retains BOTH files as primary evidence.
        routine_mutating_bytes = json.dumps(
            _batch_payload(
                batch_id="b-104",
                items=[{"id": "part-101", "kind": "standard", "state": "discontinued"}],
            )
        ).encode("utf-8")
        extra_file = incoming_dir / "notes" / "extra.md"
        extra_file.parent.mkdir(parents=True, exist_ok=True)
        extra_bytes = b"# Manual exception\nDo not auto-settle this batch.\n"
        batch_path.write_bytes(routine_mutating_bytes)
        extra_file.write_bytes(extra_bytes)

        run6 = cx.line("catalog.routine_sync").run()
        assert run6.status == "node_refused"
        _assert_uncertain_hold(run6.gate_outcome, expected_substring="incoming/notes/extra.md")
        _assert_zero_decision_writes()
        _assert_retained_evidence(
            run6.run_id,
            {
                "incoming/batch.json": routine_mutating_bytes,
                "incoming/notes/extra.md": extra_bytes,
            },
        )
        extra_file.unlink()

        # 7. Empty required record list holds with zero decision writes and retained evidence.
        empty_items_bytes = json.dumps(_batch_payload(batch_id="b-105", items=[])).encode("utf-8")
        batch_path.write_bytes(empty_items_bytes)
        run7 = cx.line("catalog.routine_sync").run()
        assert run7.status == "node_refused"
        _assert_uncertain_hold(run7.gate_outcome, expected_substring="absent or empty")
        _assert_zero_decision_writes()
        _assert_retained_evidence(run7.run_id, {"incoming/batch.json": empty_items_bytes})

        # 8. Missing required file holds with zero decision writes.
        batch_path.unlink()
        run8 = cx.line("catalog.routine_sync").run()
        assert run8.status == "node_refused"
        _assert_uncertain_hold(run8.gate_outcome, expected_substring="incoming/batch.json")
        _assert_zero_decision_writes()

        # 9. Malformed non-JSON payload holds cleanly via coverage_uncertain (not a crash)
        # and still retains the raw malformed bytes.
        bad_bytes = b"{not valid json"
        batch_path.write_bytes(bad_bytes)
        run9 = cx.line("catalog.routine_sync").run()
        assert run9.status == "node_refused"
        _assert_uncertain_hold(run9.gate_outcome, expected_substring="not valid JSON")
        _assert_zero_decision_writes()
        _assert_retained_evidence(run9.run_id, {"incoming/batch.json": bad_bytes})
    finally:
        sys.modules.pop(module_name, None)
