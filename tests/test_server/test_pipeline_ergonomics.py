"""Tests for pipeline fn= inference, pipe.test(), state_input(model=, field=), and *Row stubs."""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, TypedDict

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Field, Ref, Subject
from cruxible_client.advanced import PipelineError
from cruxible_client.contracts.authoring.inputs import CaptureContractInput
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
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
    status: Annotated[
        Literal["open", "waived", "resolved"], Field(permitted_roles=("normative", "observation"))
    ]
    summary: Annotated[str, Field(permitted_roles=("normative", "observation"))]
    tags: Annotated[list[str], Field(permitted_roles=("normative", "observation"))] = []
    due_on: Annotated[date | None, Field(permitted_roles=("normative", "observation"))] = None
    owner: Annotated[Ref[Owner] | None, Field(permitted_roles=("normative", "observation"))] = None


class Tick(Subject):
    kind: ClassVar[str] = "erg.tick"
    verdict: Annotated[
        Literal["clean", "action_needed"], Field(permitted_roles=("normative", "observation"))
    ]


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

    multi_inp = Cruxible.state_input("w", model=Waiver)
    assert multi_inp.model is Waiver
    assert multi_inp.subject_kind == "erg.waiver"
    assert multi_inp.fields == ("cve", "active")
    assert multi_inp.claim_type is None

    selected_inp = Cruxible.state_input("w_sel", model=Waiver, fields=["cve"], max_rows=25)
    assert selected_inp.fields == ("cve",)
    assert selected_inp.all == 25

    with pytest.raises(PipelineError, match=r"field= requires model="):
        Cruxible.state_input("w", field="active", claim_type="erg.waiver.active")

    with pytest.raises(PipelineError, match=r"fields= requires model="):
        Cruxible.state_input("w", fields=["active"], claim_type="erg.waiver.active")

    with pytest.raises(PipelineError, match=r"do not combine field= with fields="):
        Cruxible.state_input("w", model=Waiver, field="active", fields=["cve"])

    with pytest.raises(PipelineError, match=r"do not combine model="):
        Cruxible.state_input("w", model=Waiver, field="active", claim_type="erg.waiver.active")

    with pytest.raises(PipelineError, match=r"has no field 'missing'"):
        Cruxible.state_input("w", model=Waiver, field="missing")

    with pytest.raises(PipelineError, match=r"conflicts with"):
        Cruxible.state_input("w", model=Waiver, field="active", subject_kind="other.kind")


def test_schema_stub_emits_wire_row_typeddicts(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")
    _seed(cx)

    rendered = cx.stub()
    types_text = getattr(rendered, "types_text", None) or rendered
    assert "class AdvisoryRow(TypedDict):" in types_text
    assert "    id: str" in types_text
    assert "    due_on: str\n" in types_text
    assert "    owner: str\n" in types_text
    assert "    tags: list[str]" in types_text
    assert (
        "due_on: str | None"
        not in types_text.split("class AdvisoryRow(TypedDict):")[1].split("\n\nclass ")[0]
    )

    assert "class CompositeRow(TypedDict):" in types_text
    assert "    pkg: str" in types_text
    assert "    cve: str" in types_text

    # Minted kinds and fieldless kinds cannot be pipeline targets, so no *Row is emitted.
    assert "class Event(Subject):" in rendered
    assert "class EventRow(" not in types_text
    assert "class SemanticSubjectRow(" not in types_text

    # Verify the rendered schema.py (+ companion schema_types.py) compiles and imports cleanly.
    schema_path = tmp_path / "schema_erg.py"
    schema_path.write_text(rendered, encoding="utf-8")
    if isinstance(getattr(rendered, "types_text", None), str):
        (tmp_path / "schema_types.py").write_text(rendered.types_text, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        spec = importlib.util.spec_from_file_location("schema_erg", schema_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert hasattr(mod, "AdvisoryRow")
        assert hasattr(mod, "CompositeRow")
    finally:
        sys.modules.pop("schema_types", None)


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
    with pytest.raises(PipelineError) as exc:
        OpsTicket.emit(cx)
    assert 'Field(role="observation", ...)' in str(exc.value)
    assert 'permitted_roles=("normative", "observation")' in str(exc.value)
    assert 'pass role="normative"' in str(exc.value)
    seq_pipe = cx.pipeline(
        "erg.dual_tickets",
        inputs=[feed],
        outputs=[OpsTicket.emit(cx, role="normative"), SecTicket.emit(cx, role="normative")],
    )
    rs_names = [name for name, _target in seq_pipe.outputs]
    assert len(set(rs_names)) == 2
    assert rs_names == ["ticket", "sec_ticket"]

    # Write generated .cruxible/schema.py so TYPE_CHECKING `from schema import ...` resolves
    # strictly from the workspace schema module without any global bare-name registry.
    ws_schema = tmp_path / "ws" / ".cruxible" / "schema.py"
    ws_schema.parent.mkdir(parents=True, exist_ok=True)
    ws_schema.write_text(cx.stub(), encoding="utf-8")

    # Standalone reducer module using TYPE_CHECKING-only *Row and TriageOut TypedDict,
    # plus a postponed unimported/side-effect input annotation that MUST NOT be evaluated.
    reducer_file = tmp_path / "standalone_reducer.py"
    reducer_file.write_text(
        "from __future__ import annotations\n"
        "from typing import TYPE_CHECKING, Any, TypedDict\n"
        "if TYPE_CHECKING:\n"
        "    from schema import AdvisoryRow, TickRow\n"
        "    class TriageOut(TypedDict):\n"
        "        advisories: list[AdvisoryRow]\n"
        "        ticks: list[TickRow]\n"
        "def triage(feed: NeverEvaluatedBoom(1 / 0), waivers: list[dict[str, Any]]) -> TriageOut:\n"
        '    """Classify feed rows against active waivers."""\n'
        "    active = {w['id'] for w in waivers if w.get('active')}\n"
        "    advs = [\n"
        "        {\n"
        "            'id': row['id'],\n"
        "            'status': 'waived' if row['id'] in active else 'open',\n"
        "            'summary': row['summary'],\n"
        "            'tags': row.get('tags', []),\n"
        "            'due_on': '2026-11-01',\n"
        "            'owner': 'erg.owner/o1',\n"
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
        # Return annotations alone NEVER infer or create pipeline targets.
        with pytest.raises(PipelineError, match=r"explicit output=Emit"):
            cx.pipeline(
                "erg.triage_missing_emit",
                fn=mod.triage,
                inputs={"feed": feed, "waivers": waivers},
            )
        pipe = cx.pipeline(
            "erg.triage",
            fn=mod.triage,
            inputs={"feed": feed, "waivers": waivers},
            outputs={
                "advisories": Advisory.emit(cx),
                "ticks": Tick.emit(cx),
            },
            refusals={"ambiguous_severity": "Unmapped severity."},
        )
        assert [name for name, _ in pipe.outputs] == ["advisories", "ticks"]
        assert [t.subject_kind for _, t in pipe.outputs] == ["erg.advisory", "erg.tick"]
        assert pipe.description == "Classify feed rows against active waivers."

        doc, outcome = pipe.test(
            feed={"tick": "t1", "items": [{"id": "a1", "summary": "XSS", "tags": ["web"]}]},
            waivers=[{"id": "a1", "active": True}],
        )
        assert outcome.status == "would_write"
        assert outcome.settled is False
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
        cx.pipeline(
            "erg.bad",
            fn=bad_param,
            inputs=[feed, waivers],
            output=Advisory.emit(cx),
        )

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

    # Explicit field subset on output=Emit(...) binds only the declared emitted fields;
    # a typed *Row return annotation alone cannot create a target when Emit is omitted.
    class AdvisoryRow(TypedDict):
        id: str
        status: Literal["open", "waived", "resolved"]
        summary: str

    def single_fn(feed: Any) -> list[AdvisoryRow]:
        return [{"id": x["id"], "status": "open", "summary": x["s"]} for x in feed]

    with pytest.raises(PipelineError, match=r"explicit output=Emit"):
        cx.pipeline("erg.single_no_emit", fn=single_fn, inputs=[feed])

    single_pipe = cx.pipeline(
        "erg.single",
        fn=single_fn,
        inputs=[feed],
        output=Advisory.emit(cx, fields=("status", "summary")),
    )
    assert [f.row_field for f in single_pipe.outputs[0][1].fields] == ["status", "summary"]
    rows, out = single_pipe.test(feed=[{"id": "a2", "s": "CSRF"}])
    assert out.status == "would_write"
    assert out.settled is False
    assert rows == {"advisory": [{"id": "a2", "status": "open", "summary": "CSRF"}]}

    empty_rows, empty_out = single_pipe.test(feed=[])
    assert empty_out.status == "no_changes"
    assert empty_out.settled is False
    assert empty_rows == {"advisory": []}

    # Reject positional-only param on reducer signature.
    def pos_only(feed: Any, /) -> list[AdvisoryRow]:
        del feed
        return []

    with pytest.raises(PipelineError, match=r"positional-only"):
        cx.pipeline("erg.pos", fn=pos_only, inputs=[feed], output=Advisory.emit(cx))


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
    assert outcome.status == "refused"
    assert outcome.settled is False
    assert outcome.refusal is not None
    assert outcome.refusal.code == "ambiguous_severity"
    assert outcome.refusal.message == "Unknown severity 'weird'"
    assert outcome.refusal.affected_identities == ("erg.advisory/a1",)
    assert outcome.refusal.repair == "Escalate to security reviewer."

    def refuses_undeclared(feed: Any) -> list[dict[str, Any]]:
        del feed
        raise Declined("typo_code", "oops")

    with pytest.raises(PipelineError, match=r"undeclared code 'typo_code'"):
        pipe.test(refuses_undeclared, feed={})

    valid_row = {
        "id": "a1",
        "status": "open",
        "summary": "XSS",
        "tags": ["web"],
        "due_on": "2026-11-01",
        "owner": "erg.owner/o1",
    }

    with pytest.raises(PipelineError, match=r"unknown field\(s\) staus"):
        pipe.test(lambda feed: [{**valid_row, "staus": "open"}], feed={})

    with pytest.raises(PipelineError, match=r"missing required key field 'id'"):
        pipe.test(lambda feed: [{k: v for k, v in valid_row.items() if k != "id"}], feed={})

    # P2#7: missing required emitted field, None on non-optional field, invalid key/scalar/list/ref.
    with pytest.raises(PipelineError, match=r"missing required emitted field"):
        pipe.test(lambda feed: [{"id": "x"}], feed={})

    with pytest.raises(PipelineError, match=r"cannot be None"):
        pipe.test(lambda feed: [{**valid_row, "summary": None}], feed={})

    # Nullable Subject fields (due_on: date | None = None, owner: Ref[Owner] | None = None)
    # emit optional ('?') row contracts so None or omitted keys pass cleanly.
    opt_rows, opt_out = pipe.test(
        lambda feed: [
            {"id": "a_opt1", "status": "open", "summary": "OK", "tags": [], "due_on": None},
            {"id": "a_opt2", "status": "open", "summary": "OK", "tags": []},
        ],
        feed={},
    )
    assert opt_out.status == "would_write"
    assert opt_out.settled is False
    assert len(opt_rows["advisory"]) == 2

    with pytest.raises(PipelineError, match=r"failed key contract"):
        pipe.test(lambda feed: [{**valid_row, "id": []}], feed={})

    with pytest.raises(PipelineError, match=r"failed row contract"):
        pipe.test(lambda feed: [{**valid_row, "summary": {"k": "v"}}], feed={})

    with pytest.raises(PipelineError, match=r"failed row contract"):
        pipe.test(lambda feed: [{**valid_row, "tags": [99]}], feed={})

    with pytest.raises(PipelineError, match=r"failed row contract"):
        pipe.test(lambda feed: [{**valid_row, "due_on": "not-a-date"}], feed={})

    with pytest.raises(PipelineError, match=r"failed row contract"):
        pipe.test(lambda feed: [{**valid_row, "owner": "erg.waiver/w1"}], feed={})

    with pytest.raises(PipelineError, match=r"failed row contract"):
        pipe.test(lambda feed: [{**valid_row, "status": "closed"}], feed={})

    with pytest.raises(PipelineError, match=r"cardinality='many' and must be a list"):
        pipe.test(lambda feed: [{**valid_row, "tags": "not-a-list"}], feed={})

    with pytest.raises(PipelineError, match=r"unknown test input"):
        pipe.test(lambda feed: [], feeed={})

    with pytest.raises(PipelineError, match=r"unknown record set"):
        pipe.test(lambda feed: {"wrong": []}, feed={})


def test_pipeline_inference_module_isolation_and_stub_name_collisions(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """P1#5 + P2#9: no cross-module TicketRow hijack, and no Subject/*Row/*Patch name collisions."""
    import ast
    import types

    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws_iso")
    _seed(cx)

    # Register alpha.ticket and beta.ticket both with bare Python class name `Ticket`.
    alpha_mod = types.ModuleType("alpha_iso_mod")
    beta_mod = types.ModuleType("beta_iso_mod")
    alpha_ticket = type(
        "Ticket",
        (Subject,),
        {
            "kind": "alpha.ticket",
            "__annotations__": {
                "title": Annotated[str, Field(permitted_roles=("normative", "observation"))]
            },
            "__module__": "alpha_iso_mod",
        },
    )
    beta_ticket = type(
        "Ticket",
        (Subject,),
        {
            "kind": "beta.ticket",
            "__annotations__": {
                "title": Annotated[str, Field(permitted_roles=("normative", "observation"))]
            },
            "__module__": "beta_iso_mod",
        },
    )
    alpha_mod.Ticket = alpha_ticket  # type: ignore[attr-defined]
    beta_mod.Ticket = beta_ticket  # type: ignore[attr-defined]

    class Incident(Subject):
        kind: ClassVar[str] = "incident"
        title: str

    class IncidentRowKind(Subject):
        kind: ClassVar[str] = "incident_row"
        note: str

    class AnyKind(Subject):
        kind: ClassVar[str] = "any"
        label: str

    with cx.tx(because="Register colliding Ticket, incident/incident_row, and any kinds") as tx:
        tx.schema(alpha_ticket, beta_ticket, Incident, IncidentRowKind, AnyKind)

    # P1#5: `from alpha_iso_mod import TicketRow` MUST select alpha.ticket, never beta.ticket!
    feed = cx.file_input(
        "feed", capture_contract="erg.feed", logical_source="erg.feed", path_param="archive"
    )
    red_path = tmp_path / "alpha_reducer.py"
    red_path.write_text(
        "from __future__ import annotations\n"
        "from typing import TYPE_CHECKING, Any\n"
        "if TYPE_CHECKING:\n"
        "    from alpha_iso_mod import TicketRow as AlphaRow\n"
        "def reduce(feed: Any) -> list[AlphaRow]:\n"
        "    return [{'id': 't1', 'title': 'ok'}]\n",
        encoding="utf-8",
    )
    missing_path = tmp_path / "missing_reducer.py"
    missing_path.write_text(
        "from __future__ import annotations\n"
        "from typing import TYPE_CHECKING, Any\n"
        "if TYPE_CHECKING:\n"
        "    from missing_iso_mod import TicketRow\n"
        "def reduce(feed: Any) -> list[TicketRow]:\n"
        "    return []\n",
        encoding="utf-8",
    )
    sys.modules["alpha_iso_mod"] = alpha_mod
    sys.modules["beta_iso_mod"] = beta_mod
    try:
        spec = importlib.util.spec_from_file_location("alpha_reducer_mod", red_path)
        assert spec is not None and spec.loader is not None
        rmod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = rmod
        spec.loader.exec_module(rmod)
        # Explicit output=Emit(...) selects alpha_ticket; omitting Emit is refused.
        with pytest.raises(PipelineError, match=r"explicit output=Emit"):
            cx.pipeline("erg.alpha_missing_emit", fn=rmod.reduce, inputs=[feed])
        pipe = cx.pipeline(
            "erg.alpha_only",
            fn=rmod.reduce,
            inputs=[feed],
            output=alpha_ticket.emit(cx),
        )
        assert pipe.outputs[0][1].subject_kind == "alpha.ticket"

        mspec = importlib.util.spec_from_file_location("missing_reducer_mod", missing_path)
        assert mspec is not None and mspec.loader is not None
        mmod = importlib.util.module_from_spec(mspec)
        sys.modules[mspec.name] = mmod
        mspec.loader.exec_module(mmod)
        with pytest.raises(PipelineError, match=r"explicit output=Emit"):
            cx.pipeline("erg.missing", fn=mmod.reduce, inputs=[feed])
    finally:
        for mod_key in (
            "alpha_iso_mod",
            "beta_iso_mod",
            "alpha_reducer_mod",
            "missing_reducer_mod",
        ):
            sys.modules.pop(mod_key, None)

    # P2#9: generated schema.py (+ schema_types.py) has zero duplicate classes and no typing.Any.
    rendered = cx.stub()
    types_text = getattr(rendered, "types_text", None) or ""
    tree = ast.parse(rendered)
    types_tree = ast.parse(types_text) if types_text else ast.Module(body=[], type_ignores=[])
    class_defs = [
        node.name for node in (*tree.body, *types_tree.body) if isinstance(node, ast.ClassDef)
    ]
    assert len(class_defs) == len(set(class_defs)), f"Duplicate class defs: {class_defs}"
    assert "Any" not in class_defs
    assert "Incident" in class_defs
    assert "IncidentRow" in class_defs
    assert "IncidentRow2" in class_defs


def test_pipeline_inference_shadowing_lazy_mod_forwardref_predicates_and_json_rows(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """Astra R2 P1#3, P2#4, P2#5, and P2#6 regressions."""
    import importlib.util
    import sys
    import types
    from datetime import date
    from typing import TypedDict

    from cruxible_client.advanced import PipelineError

    client, instance_id, _key = playbill_http
    ws = tmp_path / "ws"
    ws.mkdir()
    cx = _make_sdk(client, instance_id, ws)

    class AlphaTicket(Subject):
        kind = "r2alpha.ticket"
        title: Annotated[str, Field(permitted_roles=("normative", "observation"))]

    class BetaTicket(Subject):
        kind = "r2beta.ticket"
        title: Annotated[str, Field(permitted_roles=("normative", "observation"))]

    class WorkItem(Subject):
        kind = "r2.work"
        details_summary: Annotated[
            str,
            Field(
                predicate="r2.work.details.summary", permitted_roles=("normative", "observation")
            ),
        ]
        due_date: Annotated[date | None, Field(permitted_roles=("normative", "observation"))] = None

    with cx.tx(because="Seed r2 pipeline ergonomics schemas") as seed:
        seed.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="r2.feed", shape="http_response", grade="observed"
                ),
            )
        )
        seed.schema(AlphaTicket, BetaTicket, WorkItem)

    # Write generated .cruxible/schema.py so type-only `from schema import WorkItemRow` works.
    schema_dir = ws / ".cruxible"
    schema_dir.mkdir(parents=True, exist_ok=True)
    stub_rendered = cx.stub()
    (schema_dir / "schema.py").write_text(stub_rendered, encoding="utf-8")
    if isinstance(getattr(stub_rendered, "types_text", None), str):
        (schema_dir / "schema_types.py").write_text(stub_rendered.types_text, encoding="utf-8")

    alpha_mod = types.ModuleType("r2_alpha_mod")

    class _AlphaRow(TypedDict):
        id: str
        title: str

    _AlphaRow.__name__ = "TicketRow"
    _AlphaRow.__module__ = "r2_alpha_mod"
    AlphaTicket.__module__ = "r2_alpha_mod"
    alpha_mod.__dict__["Ticket"] = AlphaTicket
    alpha_mod.__dict__["TicketRow"] = _AlphaRow

    beta_mod = types.ModuleType("r2_beta_mod")

    class _BetaRow(TypedDict):
        id: str
        title: str

    _BetaRow.__name__ = "TicketRow"
    _BetaRow.__module__ = "r2_beta_mod"
    BetaTicket.__module__ = "r2_beta_mod"
    beta_mod.__dict__["Ticket"] = BetaTicket
    beta_mod.__dict__["TicketRow"] = _BetaRow

    lazy_calls: list[str] = []
    lazy_mod = types.ModuleType("r2_lazy_mod")

    def _boom_getattr(name: str) -> object:
        lazy_calls.append(name)
        raise RuntimeError(f"lazy __getattr__ called for {name}")

    lazy_mod.__dict__["__getattr__"] = _boom_getattr

    shadow_path = tmp_path / "r2_shadow.py"
    shadow_path.write_text(
        "from __future__ import annotations\n"
        "from typing import TYPE_CHECKING, Any, TypedDict\n"
        "from r2_beta_mod import TicketRow\n"
        "class Results(TypedDict):\n"
        "    tickets: list[TicketRow]\n"
        "def multi_reduce(feed: Any) -> Results:\n"
        "    return {'tickets': [{'id': 'b1', 'title': 'ok'}]}\n"
        "def make_inner():\n"
        "    if TYPE_CHECKING:\n"
        "        from r2_alpha_mod import TicketRow\n"
        "    def inner_reduce(feed: Any) -> list[TicketRow]:\n"
        "        return [{'id': 'a1', 'title': 'ok'}]\n"
        "    return inner_reduce\n"
        "def make_lazy():\n"
        "    if TYPE_CHECKING:\n"
        "        from r2_lazy_mod import MissingRow\n"
        "    def lazy_reduce(feed: Any) -> list[MissingRow]:\n"
        "        return []\n"
        "    return lazy_reduce\n"
        "if TYPE_CHECKING:\n"
        "    from schema import WorkRow\n"
        "def work_reduce(feed: Any) -> list[WorkRow]:\n"
        "    return [{'id': 'w1', 'details_summary': 'ok', 'due_date': '2026-11-01'}]\n",
        encoding="utf-8",
    )

    feed = cx.file_input(
        "feed", capture_contract="r2.feed", logical_source="r2.feed", path_param="archive"
    )
    sys.modules["r2_alpha_mod"] = alpha_mod
    sys.modules["r2_beta_mod"] = beta_mod
    sys.modules["r2_lazy_mod"] = lazy_mod
    try:
        spec = importlib.util.spec_from_file_location("r2_shadow_mod", shadow_path)
        assert spec is not None and spec.loader is not None
        smod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = smod
        spec.loader.exec_module(smod)

        # Explicit output/outputs required; return annotations never create targets or invoke
        # lazy module __getattr__.
        with pytest.raises(PipelineError, match=r"explicit output=Emit"):
            cx.pipeline("r2.shadow_inner", fn=smod.make_inner(), inputs=[feed])
        with pytest.raises(PipelineError, match=r"explicit output=Emit"):
            cx.pipeline("r2.lazy_mod", fn=smod.make_lazy(), inputs=[feed])
        assert lazy_calls == []

        multi_pipe = cx.pipeline(
            "r2.multi_fwd",
            fn=smod.multi_reduce,
            inputs=[feed],
            outputs={"tickets": BetaTicket.emit(cx)},
        )
        assert multi_pipe.outputs[0][0] == "tickets"
        assert multi_pipe.outputs[0][1].subject_kind == "r2beta.ticket"

        work_pipe = cx.pipeline(
            "r2.work_pred",
            fn=smod.work_reduce,
            inputs=[feed],
            output=WorkItem.emit(cx),
        )
        by_rf = {f.row_field: f.predicate for f in work_pipe.outputs[0][1].fields}
        assert by_rf["details_summary"] == "r2.work.details.summary"

        # P2#6: pipe.test() rejects Python date objects, NaN floats, and non-str keys.
        with pytest.raises(PipelineError, match="JSON-serializable"):
            work_pipe.test(
                lambda feed: [{"id": "w1", "details_summary": "ok", "due_date": date(2026, 11, 1)}],
                feed={},
            )
        with pytest.raises(PipelineError, match="JSON-serializable"):
            work_pipe.test(
                lambda feed: [
                    {"id": "w1", "details_summary": float("nan"), "due_date": "2026-11-01"}
                ],
                feed={},
            )
        with pytest.raises(PipelineError, match="string keys"):
            work_pipe.test(lambda feed: [{1: "bad"}], feed={})
        ok_rows, ok_verdict = work_pipe.test(feed={})
        assert ok_verdict.status == "would_write"
        assert ok_verdict.settled is False
        assert ok_rows["work"][0]["details_summary"] == "ok"
    finally:
        for mod_key in ("r2_alpha_mod", "r2_beta_mod", "r2_lazy_mod", "r2_shadow_mod"):
            sys.modules.pop(mod_key, None)
