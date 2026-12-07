"""Tests for pipeline fn= inference, pipe.test(), state_input(model=, field=), and *Row stubs."""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, TypedDict

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Field, GateOutcome, Ref, Subject
from cruxible_client.advanced import (
    CaptureContractInput,
    CaptureContractInputRecord,
    PipelineError,
)
from cruxible_client.transport.http import CruxibleClient


class Owner(Subject):
    kind: ClassVar[str] = "erg.owner"
    name: str


class Waiver(Subject):
    kind: ClassVar[str] = "erg.waiver"
    cve: str
    active: bool


class Advisory(Subject):
    kind: ClassVar[str] = "erg.advisory"
    status: Literal["open", "waived", "resolved"]
    summary: str
    tags: list[str] = []
    due_on: date | None = None
    owner: Ref[Owner] | None = None


class Tick(Subject):
    kind: ClassVar[str] = "erg.tick"
    verdict: Literal["clean", "action_needed"]


class CompositeItem(Subject):
    kind: ClassVar[str] = "erg.composite"
    key: ClassVar[tuple[str, ...]] = ("pkg", "cve")
    pkg: Annotated[str, Field(key=True)]
    cve: Annotated[str, Field(key=True)]
    severity: Literal["low", "high"]


class MintedEvent(Subject):
    kind: ClassVar[str] = "erg.event"
    minted = True
    note: str


class _FakeRefusal:
    def __init__(self, code: str, message: str, detail: dict[str, Any]) -> None:
        self.code = code
        self.message = message
        self.detail = detail


class Declined(Exception):
    """Minimal stand-in matching cruxible_provider_runtime.errors.Declined."""

    def __init__(self, code: str, message: str, **detail: Any) -> None:
        self.refusal = _FakeRefusal(code=code, message=message, detail=detail)
        super().__init__(f"{code}: {message}")


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 10, 5, 12, tzinfo=UTC),
    )


def _seed(cx: Cruxible) -> None:
    with cx.tx(because="Seed ergonomics vocabulary and capture contract") as tx:
        tx.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="erg.feed",
                    shape="http_response",
                    grade="observed",
                ),
            )
        )
        tx.schema(Owner, Waiver, Advisory, Tick, CompositeItem, MintedEvent)
    assert tx.receipt is not None and tx.receipt.status == "accepted"


def test_state_input_model_and_field_validation() -> None:
    inp = Cruxible.state_input("active_waivers", model=Waiver, field="active", all=500)
    assert inp.claim_type == "erg.waiver.active"
    assert inp.subject_kind == "erg.waiver"
    assert inp.all == 500

    id_inp = Cruxible.state_input("waiver_ids", model=Waiver, field="id", all=100)
    assert id_inp.claim_type == "erg.waiver.id"

    with pytest.raises(PipelineError, match=r"requires field="):
        Cruxible.state_input("w", model=Waiver)

    with pytest.raises(PipelineError, match=r"field= requires model="):
        Cruxible.state_input("w", field="active", claim_type="erg.waiver.active")

    with pytest.raises(PipelineError, match=r"do not combine model="):
        Cruxible.state_input("w", model=Waiver, field="active", claim_type="erg.waiver.active")

    with pytest.raises(PipelineError, match=r"has no field 'missing'"):
        Cruxible.state_input("w", model=Waiver, field="missing")

    with pytest.raises(PipelineError, match=r"conflicts with"):
        Cruxible.state_input("w", model=Waiver, field="active", subject_kind="other.kind")


def test_schema_stub_emits_wire_row_typeddicts(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")
    _seed(cx)

    rendered = cx.stub()
    assert "Required" in rendered
    assert "class AdvisoryRow(TypedDict, total=False):" in rendered
    assert "    id: Required[str]" in rendered
    assert "    due_on: str | None" in rendered
    assert "    owner: str | None" in rendered
    assert "    tags: list[str]" in rendered

    assert "class CompositeRow(TypedDict, total=False):" in rendered
    assert "    pkg: Required[str]" in rendered
    assert "    cve: Required[str]" in rendered

    # Minted kinds and fieldless kinds cannot be pipeline targets, so no *Row is emitted.
    assert "class Event(Subject):" in rendered
    assert "class EventRow(" not in rendered
    assert "class SemanticSubjectRow(" not in rendered

    # Verify the rendered schema.py compiles and imports cleanly.
    schema_path = tmp_path / "schema_erg.py"
    schema_path.write_text(rendered, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("schema_erg", schema_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert hasattr(mod, "AdvisoryRow")
    assert hasattr(mod, "CompositeRow")


def test_pipeline_fn_inference_type_checking_typeddict_and_param_validation(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")
    _seed(cx)

    feed = cx.file_input(
        "feed", capture_contract="erg.feed", logical_source="erg.feed", path_param="archive"
    )
    waivers = cx.state_input("waivers", model=Waiver, field="active", all=100)

    # Sequence outputs with colliding leaf names disambiguate cleanly.
    class OpsTicket(Subject):
        kind: ClassVar[str] = "ops.ticket"
        title: str

    class SecTicket(Subject):
        kind: ClassVar[str] = "sec.ticket"
        title: str

    with cx.tx(because="Add colliding ticket kinds") as tx:
        tx.schema(OpsTicket, SecTicket)
    seq_pipe = cx.pipeline(
        "erg.dual_tickets",
        inputs=[feed],
        outputs=[OpsTicket.emit(cx), SecTicket.emit(cx)],
    )
    rs_names = [name for name, _target in seq_pipe.outputs]
    assert len(set(rs_names)) == 2
    assert rs_names == ["ticket", "sec_ticket"]

    # Standalone reducer module using TYPE_CHECKING-only *Row and TriageOut TypedDict.
    reducer_file = tmp_path / "standalone_reducer.py"
    reducer_file.write_text(
        "from __future__ import annotations\n"
        "from typing import TYPE_CHECKING, Any, TypedDict\n"
        "if TYPE_CHECKING:\n"
        "    from schema import AdvisoryRow, TickRow\n"
        "    class TriageOut(TypedDict):\n"
        "        advisories: list[AdvisoryRow]\n"
        "        ticks: list[TickRow]\n"
        "def triage(feed: Any, waivers: list[dict[str, Any]]) -> TriageOut:\n"
        '    """Classify feed rows against active waivers."""\n'
        "    active = {w['id'] for w in waivers if w.get('active')}\n"
        "    advs = [\n"
        "        {\n"
        "            'id': row['id'],\n"
        "            'status': 'waived' if row['id'] in active else 'open',\n"
        "            'summary': row['summary'],\n"
        "            'tags': row.get('tags', []),\n"
        "        }\n"
        "        for row in feed['items']\n"
        "    ]\n"
        "    verdict = 'action_needed' if any(a['status'] == 'open' for a in advs) else 'clean'\n"
        "    return {'advisories': advs, 'ticks': [{'id': feed['tick'], 'verdict': verdict}]}\n",
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("standalone_reducer_mod", reducer_file)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
        pipe = cx.pipeline(
            "erg.triage",
            fn=mod.triage,
            inputs={"feed": feed, "waivers": waivers},
            refusals={"ambiguous_severity": "Unmapped severity."},
        )
        assert [name for name, _ in pipe.outputs] == ["advisories", "ticks"]
        assert [t.subject_kind for _, t in pipe.outputs] == ["erg.advisory", "erg.tick"]
        assert pipe.description == "Classify feed rows against active waivers."

        doc, outcome = pipe.test(
            feed={"tick": "t1", "items": [{"id": "a1", "summary": "XSS", "tags": ["web"]}]},
            waivers=[{"id": "a1", "active": True}],
        )
        assert outcome == GateOutcome(status="settled", cause="settled")
        assert doc is not None
        assert doc["advisories"][0]["status"] == "waived"
        assert doc["ticks"] == [{"id": "t1", "verdict": "clean"}]
    finally:
        sys.modules.pop(spec.name, None)

    # Reject unknown required parameter in fn=.
    def bad_param(feed: Any, waiver: list[dict[str, Any]]) -> list[Advisory]:
        del feed, waiver
        return []

    with pytest.raises(PipelineError, match=r"does not match any declared input"):
        cx.pipeline("erg.bad", fn=bad_param, inputs=[feed, waivers])

    # Reject async and generator reducers.
    async def async_fn(feed: Any) -> list[Advisory]:
        del feed
        return []

    def gen_fn(feed: Any) -> Any:
        yield feed

    with pytest.raises(PipelineError, match=r"async"):
        cx.pipeline("erg.async", fn=async_fn, inputs=[feed], outputs=Advisory.emit(cx))
    with pytest.raises(PipelineError, match=r"generator"):
        cx.pipeline("erg.gen", fn=gen_fn, inputs=[feed], outputs=Advisory.emit(cx))

    # Runtime TypedDict with Subject/Row inference.
    class AdvisoryRow(TypedDict, total=False):
        id: str
        status: Literal["open", "waived", "resolved"]
        summary: str

    def single_fn(feed: Any) -> list[AdvisoryRow]:
        return [{"id": x["id"], "status": "open", "summary": x["s"]} for x in feed]

    single_pipe = cx.pipeline("erg.single", fn=single_fn, inputs=[feed])
    rows, out = single_pipe.test(feed=[{"id": "a2", "s": "CSRF"}])
    assert out.status == "settled"
    assert rows == {"advisory": [{"id": "a2", "status": "open", "summary": "CSRF"}]}

    empty_rows, empty_out = single_pipe.test(feed=[])
    assert empty_out == GateOutcome(status="no_changes", cause="no_changes")
    assert empty_rows == {"advisory": []}


def test_pipeline_test_catches_refusals_and_row_defects(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")
    _seed(cx)

    feed = cx.file_input(
        "feed", capture_contract="erg.feed", logical_source="erg.feed", path_param="archive"
    )
    pipe = cx.pipeline(
        "erg.check",
        inputs=[feed],
        outputs=Advisory.emit(cx),
        refusals={"ambiguous_severity": "Unmapped severity."},
    )

    def refuses_declared(feed: Any) -> list[dict[str, Any]]:
        del feed
        raise Declined(
            "ambiguous_severity",
            "Unknown severity 'weird'",
            affected_identities=["erg.advisory/a1"],
            repair="Escalate to security reviewer.",
        )

    doc, outcome = pipe.test(refuses_declared, feed={})
    assert doc is None
    assert outcome == GateOutcome(
        status="review_required",
        cause="declared_domain_refusal",
        code="ambiguous_severity",
        message="Unknown severity 'weird'",
        affected_identities=("erg.advisory/a1",),
        repair="Escalate to security reviewer.",
        retryable=False,
    )

    def refuses_undeclared(feed: Any) -> list[dict[str, Any]]:
        del feed
        raise Declined("typo_code", "oops")

    with pytest.raises(PipelineError, match=r"undeclared code 'typo_code'"):
        pipe.test(refuses_undeclared, feed={})

    with pytest.raises(PipelineError, match=r"unknown field\(s\) staus"):
        pipe.test(lambda feed: [{"id": "a1", "staus": "open"}], feed={})

    with pytest.raises(PipelineError, match=r"missing required key field 'id'"):
        pipe.test(lambda feed: [{"status": "open"}], feed={})

    with pytest.raises(PipelineError, match=r"invalid enum value 'closed'"):
        pipe.test(lambda feed: [{"id": "a1", "status": "closed"}], feed={})

    with pytest.raises(PipelineError, match=r"cardinality='many' and must be a list"):
        pipe.test(lambda feed: [{"id": "a1", "tags": "not-a-list"}], feed={})

    with pytest.raises(PipelineError, match=r"unknown test input"):
        pipe.test(lambda feed: [], feeed={})

    with pytest.raises(PipelineError, match=r"unknown record set"):
        pipe.test(lambda feed: {"wrong": []}, feed={})
