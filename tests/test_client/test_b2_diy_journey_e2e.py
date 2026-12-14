"""End-to-end DIY-equivalent journey conformance test for Cruxible 0.7.3 Batch 2.

Exercises the complete user-facing workflow across Commits 1-3 with zero private SDK
imports and zero raw Query AST dicts inside the journey:
  seed -> stateful pipeline with cx.state_input(model=M) -> schema + mandate replacement
  succession (replace_mandate, scope="from_pipeline", enable=True) -> citation-preserving
  enum/value migration (Field(revision_evidence="accumulate") + tx.update(keep_citations=True))
  -> cx.run_source_captures(run_id) + Capture-grouped get <subject> --detail evidence ->
  dedup-hold zero-wake + based_on=().
"""

from __future__ import annotations

import ast
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any, ClassVar, Literal

import pytest

from cruxible_client import (
    CaptureView,
    Cruxible,
    Field,
    Subject,
    cite,
)
from cruxible_client.contracts.get_reads import GetSubjectEvidence
from cruxible_client.contracts.get_text import claim_proof_based_on
from cruxible_client.contracts.operational_reads import GetLineCard, GetMandateCard
from cruxible_core.runtime import host_api
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from tests.test_server.test_provider_installation import (  # noqa: F401
    installer_http,
)
from tests.test_server.test_provider_publish import publisher  # noqa: F401


class DiyItemV1(Subject):
    kind: ClassVar[str] = "diy.item"
    summary: Annotated[
        str,
        Field(role="normative", permitted_roles=("normative", "observation")),
    ]
    status: Annotated[
        Literal["open", "triaged", "closed"],
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            revision_evidence="accumulate",
        ),
    ] = "open"
    tags: Annotated[
        list[str],
        Field(role="normative", permitted_roles=("normative", "observation")),
    ] = []


class DiyItemV2(Subject):
    kind: ClassVar[str] = "diy.item"
    summary: Annotated[
        str,
        Field(role="normative", permitted_roles=("normative", "observation")),
    ]
    status: Annotated[
        Literal["open", "triaged", "resolved", "closed"],
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            revision_evidence="accumulate",
        ),
    ] = "open"
    tags: Annotated[
        list[str],
        Field(role="normative", permitted_roles=("normative", "observation")),
    ] = []
    priority: Annotated[
        Literal["low", "high"] | None,
        Field(role="normative", permitted_roles=("normative", "observation")),
    ] = None


def _run_diy_journey(
    cx: Cruxible,
    workspace: Path,
    *,
    reducer_v1: Path,
    reducer_v2: Path,
    runtime_wheel: Path,
) -> dict[str, Any]:
    """Full public-SDK journey with zero private imports and zero raw Query AST dicts."""
    # 1. Seed schema, primary evidence file, initial Subjects, same-tx tx.note, and manual based_on
    primary_doc = workspace / "primary_report.txt"
    primary_doc.write_text(
        "Primary audit: item-1 needs triage; item-2 tracks upstream.\n",
        encoding="utf-8",
    )
    feed_file = workspace / "feed.json"
    feed_file.write_text(
        json.dumps(
            {
                "updates": [
                    {"id": "item-1", "status": "triaged", "priority": "high"},
                    {"id": "item-2", "status": "triaged", "priority": "low"},
                ]
            }
        ),
        encoding="utf-8",
    )

    with cx.tx(because="Seed DiyItemV1 schema and upstream item") as tx:
        tx.schema(DiyItemV1)
        tx.put(
            DiyItemV1(id="up-1", summary="Upstream driver", status="open", tags=["core"]),
            cite=cite(primary_doc, whole=True),
        )
    up_card = cx.get("diy.item/up-1")
    up_status_claim = next(row.claim for row in up_card.value.claims if row.predicate == "status")
    assert isinstance(up_status_claim, str)

    with cx.tx(because="Seed item-1 + same-tx note + item-2 pinned based_on=[up-1#status]") as tx:
        tx.put(
            DiyItemV1(id="item-1", summary="Audit target", status="open", tags=["audit"]),
            cite=cite(primary_doc, whole=True),
        )
        tx.note(
            "audit_notes.md",
            heading="Item 1 Intake",
            text="Filed from primary_report.txt in the same transaction.",
            about=["diy.item/item-1"],
        )
        tx.put(
            DiyItemV1(id="item-2", summary="Downstream target", status="open", tags=["sync"]),
            cite=cite(primary_doc, whole=True),
            based_on=[up_status_claim],
        )

    # Confirm same-tx string note landed and item-2 carries the manual based_on pin pre-run
    assert len(cx.get("diy.item/item-1", detail="notes").value.notes) == 1
    item2_status_before = next(
        row.claim for row in cx.get("diy.item/item-2").value.claims if row.predicate == "status"
    )
    assert isinstance(item2_status_before, str)
    pins_before = claim_proof_based_on(
        cx.get(item2_status_before, detail="proof").value.model_dump(mode="json")
    )
    assert len(pins_before) == 1

    # Record primary Capture digests on item-1#status and item-1#summary before revisions
    item1_ev_before = cx.get("diy.item/item-1", detail="evidence").value
    assert isinstance(item1_ev_before, GetSubjectEvidence)
    primary_status_cap = next(
        c.digest
        for c in item1_ev_before.captures
        if c.origin == "independent" and "status" in c.fields
    )
    primary_summary_cap = next(
        c.digest
        for c in item1_ev_before.captures
        if c.origin == "independent" and "summary" in c.fields
    )

    # 2. Build stateful pipeline V1 using native multi-field cx.state_input(model=DiyItemV1)
    #    + cx.file_input(...) with CaptureView.text / .raw_bytes parity.
    seen_test_state: list[dict[str, Any]] = []

    def reconcile_v1(items: list[dict[str, Any]], feed: Any) -> list[dict[str, Any]]:
        seen_test_state.clear()
        seen_test_state.extend(items)
        # Exercise CaptureView.text property & .raw_bytes parity
        assert isinstance(feed.text, str) and len(feed.raw_bytes) > 0
        by_id = {row["subject_id"]: row for row in items}
        payload = json.loads(feed.text)
        out: list[dict[str, Any]] = []
        for upd in payload["updates"]:
            cur = by_id.get(upd["id"])
            if cur is not None:
                out.append(
                    {
                        "id": upd["id"],
                        "summary": cur["summary"],
                        "status": upd["status"],
                        "tags": cur.get("tags", []),
                    }
                )
        return out

    pipe_v1 = cx.pipeline(
        "diy.reconcile",
        inputs=[
            cx.state_input("items", model=DiyItemV1),
            cx.file_input(
                "feed",
                path="feed.json",
                capture_contract="diy.feed_raw",
                logical_source="diy.feed",
            ),
        ],
        outputs=DiyItemV1.emit(cx, role="normative"),
        fn=reconcile_v1,
    )

    # pipe.test() auto-hydrates multi-field state_input rows identically to live line run
    feed_bytes = feed_file.read_bytes()
    feed_text = feed_bytes.decode("utf-8")
    test_feed = SimpleNamespace(
        text=feed_text,
        raw_bytes=feed_bytes,
        json=lambda: json.loads(feed_text),
    )
    test_doc, test_outcome = pipe_v1.test(feed=test_feed)
    assert test_doc is not None and test_outcome.status == "would_write"
    assert test_outcome.settled is False
    assert len(seen_test_state) == 3
    item1_test_row = next(r for r in seen_test_state if r["subject_id"] == "item-1")
    assert item1_test_row["summary"] == "Audit target"
    assert item1_test_row["tags"] == ["audit"]

    with cx.tx(because="Stage initial diy.reconcile procedure and state query") as tx:
        tx.stage(pipe_v1)

    # publish_provider() defaults fn="reconcile_v1" AND refreshes pipe_v1._coordinate
    pub1 = pipe_v1.publish_provider(reducer_v1, runtime_wheel=runtime_wheel)
    assert pub1.install.status == "ready"

    # Stage Line + settle Mandate diy_m1 with ISO expires_at and opt-in enable=True
    with cx.tx(because="Bind diy.reconcile line + diy_m1 settle mandate + enable") as tx:
        tx.stage(
            pipe_v1,
            provider=pub1.install.build,
            mandate="settle",
            mandate_name="diy_m1",
            expires_at="2028-06-01T00:00:00Z",
            enable=True,
        )
    line_v1 = cx.get("Line:diy.reconcile").value
    assert isinstance(line_v1, GetLineCard)
    assert line_v1.enablements and line_v1.enablements[0].state == "running"

    run1 = cx.line("diy.reconcile").run()
    assert run1.gate_outcome is not None and run1.gate_outcome.status == "settled"
    assert cx.get(DiyItemV1, "item-1").status == "triaged"
    assert cx.get(DiyItemV1, "item-2").status == "triaged"

    # Verify Field(revision_evidence="accumulate") kept item-1's primary file citation!
    item1_ev_after_run1 = cx.get("diy.item/item-1", detail="evidence").value
    assert isinstance(item1_ev_after_run1, GetSubjectEvidence)
    assert any(
        c.digest == primary_status_cap and "status" in c.fields
        for c in item1_ev_after_run1.captures
    )

    # Verify Procedure revision passed based_on=(), clearing item-2's manual based_on pin!
    item2_status_after = next(
        row.claim for row in cx.get("diy.item/item-2").value.claims if row.predicate == "status"
    )
    assert isinstance(item2_status_after, str)
    pins_after = claim_proof_based_on(
        cx.get(item2_status_after, detail="proof").value.model_dump(mode="json")
    )
    assert pins_after == ()

    # Mutating upstream up-1 MUST NOT flag item-2#status as stale
    with cx.tx(because="Mutate upstream up-1 after procedure revision") as tx:
        tx.update(DiyItemV1, "up-1", status="closed")
    item2_row_post_up = next(
        row for row in cx.get("diy.item/item-2").value.claims if row.predicate == "status"
    )
    assert "stale" not in item2_row_post_up.flags

    # 3. Schema expansion + trust-preserving Mandate replacement succession in ONE tx
    def reconcile_v2(items: list[dict[str, Any]], feed: Any) -> list[dict[str, Any]]:
        by_id = {row["subject_id"]: row for row in items}
        payload = json.loads(feed.text)
        out: list[dict[str, Any]] = []
        for upd in payload["updates"]:
            cur = by_id.get(upd["id"])
            if cur is not None:
                out.append(
                    {
                        "id": upd["id"],
                        "summary": cur["summary"],
                        "status": upd["status"],
                        "tags": cur.get("tags", []),
                        "priority": upd["priority"],
                    }
                )
        return out

    with cx.tx(because="Expand schema to DiyItemV2 (adds priority + resolved status)") as tx:
        tx.schema(DiyItemV2)

    pipe_v2 = cx.pipeline(
        "diy.reconcile",
        inputs=[
            cx.state_input("items", model=DiyItemV2),
            cx.file_input(
                "feed",
                path="feed.json",
                capture_contract="diy.feed_raw",
                logical_source="diy.feed",
            ),
        ],
        outputs=DiyItemV2.emit(cx, role="normative"),
        fn=reconcile_v2,
    )
    pub2 = pipe_v2.publish_provider(reducer_v2, runtime_wheel=runtime_wheel)
    assert pub2.install.status == "ready"

    with cx.tx(because="Succeed pipeline + replace diy_m1 with diy_m2 + enable") as tx:
        tx.stage(
            pipe_v2,
            provider=pub2.install.build,
            mandate="settle",
            replace_mandate="diy_m1",
            mandate_name="diy_m2",
            scope="from_pipeline",
            expires_at="2028-12-01T00:00:00Z",
            enable=True,
        )
    m1_card = cx.get("Mandate:diy_m1").value
    m2_card = cx.get("Mandate:diy_m2").value
    assert isinstance(m1_card, GetMandateCard) and m1_card.state == "retired"
    assert isinstance(m2_card, GetMandateCard) and m2_card.state == "active"

    run2 = cx.line("diy.reconcile").run()
    assert run2.gate_outcome is not None and run2.gate_outcome.status == "settled"
    item1_v2 = cx.get(DiyItemV2, "item-1")
    assert item1_v2.priority == "high"
    assert cx.get(DiyItemV2, "item-2").priority == "low"

    # Repeated idempotent run produces zero spurious wakes / duplicate findings in next
    next_before_repeat = cx.next()
    run2_repeat = cx.line("diy.reconcile").run()
    assert run2_repeat.status == "succeeded"
    next_after_repeat = cx.next()
    assert [i.item_id for i in next_after_repeat.items] == [
        i.item_id for i in next_before_repeat.items
    ]

    # 4. Citation-preserving manual enum/value migration (keep_citations=True on replace-mode
    #    summary AND accumulate-mode status -> "resolved")
    with cx.tx(
        because="Migrate item-1 summary & status to resolved keeping primary citations"
    ) as tx:
        tx.update(
            DiyItemV2,
            "item-1",
            summary="Audit target (migrated)",
            status="resolved",
            keep_citations=True,
        )
    item1_ev_final = cx.get("diy.item/item-1", detail="evidence").value
    assert isinstance(item1_ev_final, GetSubjectEvidence)
    assert any(
        c.digest == primary_status_cap and "status" in c.fields for c in item1_ev_final.captures
    )
    assert any(
        c.digest == primary_summary_cap and "summary" in c.fields for c in item1_ev_final.captures
    )

    # 5. Primary provenance via cx.run_source_captures(run_id) + CaptureView parity
    src_caps = cx.run_source_captures(run2.run_id)
    assert len(src_caps) >= 1
    assert any(c.source == "diy.feed" for c in src_caps)
    assert all(c.grade != "derived" for c in src_caps)
    feed_cap_view = cx.capture(src_caps[0].digest)
    assert isinstance(feed_cap_view, CaptureView)
    assert "item-1" in feed_cap_view.text
    assert feed_cap_view.raw_bytes == feed_cap_view.content

    # 6. cx.list(Model) & cx.list("kind") parity + single-arg tx.retire("CLM-...")
    typed_all = cx.list(DiyItemV2, limit=50)
    raw_all = cx.list("diy.item", limit=50)
    assert {m.id for m in typed_all} == {"up-1", "item-1", "item-2"}
    assert {r["subject_id"] for r in raw_all} == {"up-1", "item-1", "item-2"}

    item2_priority_claim = next(
        row.claim for row in cx.get("diy.item/item-2").value.claims if row.predicate == "priority"
    )
    assert isinstance(item2_priority_claim, str)
    with cx.tx(because="Retire single claim via bare CLM handle") as tx:
        tx.retire(item2_priority_claim)
    assert cx.get(DiyItemV2, "item-2").priority is None

    return {
        "run1_id": run1.run_id,
        "run2_id": run2.run_id,
        "primary_cap": primary_status_cap,
    }


def test_b2_diy_journey_has_zero_private_imports_and_zero_raw_query_ast() -> None:
    """Mechanically verifies _run_diy_journey uses zero private imports and zero raw Query ASTs."""
    source = inspect.getsource(_run_diy_journey)
    tree = ast.parse(source)
    forbidden_names = {
        "QueryDefinition",
        "QuerySpecInput",
        "QuerySubjectFieldRef",
        "QueryDefinitionInput",
        "cruxible_core",
    }
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            mod = getattr(node, "module", "") or ""
            assert not mod.startswith("cruxible_core"), f"private core import: {mod}"
            for alias in node.names:
                assert not alias.name.startswith("_"), f"private import: {alias.name}"
                assert alias.name not in forbidden_names, f"raw Query AST import: {alias.name}"
        elif isinstance(node, ast.Name):
            assert node.id not in forbidden_names, f"raw Query AST symbol: {node.id}"
        elif isinstance(node, ast.Attribute):
            assert not node.attr.startswith("_"), f"private attribute access: .{node.attr}"


def test_b2_diy_journey_end_to_end(
    publisher: tuple[Any, Any, str, Any, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full live DIY-equivalent E2E journey covering every Batch 2 capability together."""
    _http, client, instance_id, _reviewer, runtime = publisher
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True)
    host_api.attach_workspace(instance_id, str(workspace))
    manager = get_playbill_manager()
    operator = manager.provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(workspace.resolve()),)}),
    )

    reducer_v1 = tmp_path / "reducer_v1.py"
    reducer_v1.write_text(
        "import json\n\n"
        "def helper_index(items):\n"
        "    return {row['subject_id']: row for row in items}\n\n"
        "def reconcile_v1(items, feed):\n"
        "    assert isinstance(feed.text, str) and len(feed.raw_bytes) > 0\n"
        "    by_id = helper_index(items)\n"
        "    payload = json.loads(feed.text)\n"
        "    out = []\n"
        "    for upd in payload['updates']:\n"
        "        cur = by_id.get(upd['id'])\n"
        "        if cur is not None:\n"
        "            out.append({\n"
        "                'id': upd['id'],\n"
        "                'summary': cur['summary'],\n"
        "                'status': upd['status'],\n"
        "                'tags': cur.get('tags', []),\n"
        "            })\n"
        "    return out\n",
        encoding="utf-8",
    )

    reducer_v2 = tmp_path / "reducer_v2.py"
    reducer_v2.write_text(
        "import json\n\n"
        "def helper_index(items):\n"
        "    return {row['subject_id']: row for row in items}\n\n"
        "def reconcile_v2(items, feed):\n"
        "    assert isinstance(feed.text, str) and len(feed.raw_bytes) > 0\n"
        "    by_id = helper_index(items)\n"
        "    payload = json.loads(feed.text)\n"
        "    out = []\n"
        "    for upd in payload['updates']:\n"
        "        cur = by_id.get(upd['id'])\n"
        "        if cur is not None:\n"
        "            out.append({\n"
        "                'id': upd['id'],\n"
        "                'summary': cur['summary'],\n"
        "                'status': upd['status'],\n"
        "                'tags': cur.get('tags', []),\n"
        "                'priority': upd['priority'],\n"
        "            })\n"
        "    return out\n",
        encoding="utf-8",
    )

    cx = Cruxible._from_client(  # noqa: SLF001
        client,
        instance_id=instance_id,
        workspace=workspace,
    )
    summary = _run_diy_journey(
        cx,
        workspace,
        reducer_v1=reducer_v1,
        reducer_v2=reducer_v2,
        runtime_wheel=runtime,
    )
    assert summary["run1_id"]
    assert summary["run2_id"]
    assert summary["primary_cap"].startswith("sha256:")
