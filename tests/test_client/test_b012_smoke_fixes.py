"""Regression tests for product bugs discovered in the 0.7.3 B0+B1+B2 starlette smoke.

Covers:
1. Model.emit(cx) and *Row TypedDict optionality: nullable T | None Subject fields
   and NotRequired / T | None TypedDict fields render optional ('?') row-Contract
   spellings so None or omitted values extract as FieldAbsent and settle with zero
   extract_refused.absent_required refusals and needs_attention=False.
2. Single-file workspace.file reads populate envelope.source.coordinate['relative_path']
   (parity with workspace.files globs), so direct Capture proof readers see the file path
   without having to walk Run source_read receipts.
3. SDK ergonomics: tx.stage(..., provider=pub) accepts
   PublishResult or ProviderInstallResult directly, and RunSourceCapture exposes .capture_id.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, NotRequired, TypedDict

import pytest

from cruxible_client import Cruxible, Field, Subject
from cruxible_client.advanced import PipelineError
from cruxible_client.authoring.pipeline import _row_field_spelling
from cruxible_core.runtime import host_api
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from tests.test_server.conftest import playbill_http  # noqa: F401
from tests.test_server.test_provider_installation import (  # noqa: F401
    installer_http,
)
from tests.test_server.test_provider_publish import publisher  # noqa: F401


class _NullableAdvisory(Subject):
    kind: ClassVar[str] = "smoke.advisory"
    status: Annotated[
        Literal["affected", "not_imported", "version_safe"],
        Field(role="normative", permitted_roles=("normative", "observation")),
    ]
    affected_since_date: Annotated[
        str | None,
        Field(role="normative", permitted_roles=("normative", "observation")),
    ] = None
    sla_due_date: Annotated[
        str | None,
        Field(role="normative", permitted_roles=("normative", "observation")),
    ] = None


def test_nullable_model_emit_and_typeddict_optional_row_spellings(
    playbill_http: tuple[Any, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Model.emit(cx) preserves SubjectFieldInfo.optional, and *Row honors NotRequired / | None."""
    from cruxible_client.transport.http import CruxibleClient

    http_client, instance_id, _key = playbill_http
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = http_client  # type: ignore[attr-defined]  # noqa: SLF001
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    cx = Cruxible._from_client(transport, instance_id=instance_id, workspace=ws)  # noqa: SLF001

    with cx.tx(because="Define smoke.advisory schema") as tx:
        tx.schema(_NullableAdvisory)

    target = _NullableAdvisory.emit(cx, role="normative")
    by_field = {f.row_field: f for f in target.fields}
    assert by_field["status"].optional is False
    assert by_field["affected_since_date"].optional is True
    assert by_field["sla_due_date"].optional is True
    assert not _row_field_spelling(by_field["status"]).endswith("?")
    assert _row_field_spelling(by_field["affected_since_date"]).endswith("?")
    assert _row_field_spelling(by_field["sla_due_date"]).endswith("?")

    feed = cx.file_input(
        "feed",
        path="feed.json",
        capture_contract="smoke.feed_raw",
        logical_source="smoke.feed",
    )
    pipe = cx.pipeline("smoke.nullable_check", inputs=[feed], outputs=target)

    # Required field None still fails fast in pipe.test().
    with pytest.raises(PipelineError, match=r"cannot be None"):
        pipe.test(lambda feed: [{"id": "ADV-1", "status": None}], feed={})

    # Nullable fields accept both explicit None and omitted keys, while still validating strings.
    rows, verdict = pipe.test(
        lambda feed: [
            {
                "id": "ADV-1",
                "status": "not_imported",
                "affected_since_date": None,
                "sla_due_date": None,
            },
            {"id": "ADV-2", "status": "version_safe"},
            {
                "id": "ADV-3",
                "status": "affected",
                "affected_since_date": "2027-01-24",
                "sla_due_date": "2027-01-31",
            },
        ],
        feed={},
    )
    assert verdict.status == "would_write"
    assert verdict.settled is False
    assert len(rows["advisory"]) == 3

    with pytest.raises(PipelineError, match=r"failed row contract"):
        pipe.test(
            lambda feed: [{"id": "ADV-4", "status": "affected", "sla_due_date": 12345}],
            feed={},
        )

    # TypedDict *Row return annotations never infer targets when Emit is omitted;
    # explicit output=Emit(...) governs target fields and model optionality.
    class _NullableAdvisoryRow(TypedDict):
        id: str
        status: Literal["affected", "not_imported", "version_safe"]
        affected_since_date: NotRequired[str]
        sla_due_date: str | None

    def infer_fn(feed: Any) -> list[_NullableAdvisoryRow]:
        del feed
        return [{"id": "ADV-1", "status": "not_imported", "sla_due_date": None}]

    with pytest.raises(PipelineError, match=r"explicit output=Emit"):
        cx.pipeline("smoke.inferred_opt", fn=infer_fn, inputs=[feed])

    explicit_pipe = cx.pipeline(
        "smoke.explicit_opt",
        fn=infer_fn,
        inputs=[feed],
        output=_NullableAdvisory.emit(cx),
    )
    explicit_by_field = {f.row_field: f for f in explicit_pipe.outputs[0][1].fields}
    assert explicit_by_field["status"].optional is False
    assert explicit_by_field["affected_since_date"].optional is True
    assert explicit_by_field["sla_due_date"].optional is True
    _, exp_verdict = explicit_pipe.test(feed={})
    assert exp_verdict.status == "would_write"
    assert exp_verdict.settled is False


def test_live_pipeline_nullable_fields_settle_without_absent_required(
    publisher: tuple[Any, Any, str, Any, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live Line settles nullable Model.emit(cx) rows with 0 refusals and needs_attention=False."""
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

    feed = workspace / "current_tick.json"
    feed.write_text(
        json.dumps(
            [
                {
                    "id": "ADV-057",
                    "status": "not_imported",
                    "affected_since_date": None,
                    "sla_due_date": None,
                },
                {
                    "id": "ADV-058",
                    "status": "version_safe",
                },
                {
                    "id": "ADV-059",
                    "status": "affected",
                    "affected_since_date": "2027-01-24",
                    "sla_due_date": "2027-01-31",
                },
            ]
        ),
        encoding="utf-8",
    )

    reducer = tmp_path / "nullable_reducer.py"
    reducer.write_text(
        "import json\n\ndef reduce_advisories(feed):\n    return json.loads(feed.text)\n",
        encoding="utf-8",
    )

    cx = Cruxible._from_client(client, instance_id=instance_id, workspace=workspace)  # noqa: SLF001
    with cx.tx(because="Register nullable advisory model") as tx:
        tx.schema(_NullableAdvisory)

    pipe = cx.pipeline(
        "smoke.gate",
        inputs=cx.file_input(
            "feed",
            path="current_tick.json",
            capture_contract="smoke.tick_raw",
            logical_source="smoke.tick",
        ),
        outputs=_NullableAdvisory.emit(cx, role="normative"),
        fn=lambda feed: [],
    )
    with cx.tx(because="Stage smoke.gate") as tx:
        tx.stage(pipe)
    pub = pipe.publish_provider(reducer, fn="reduce_advisories", runtime_wheel=runtime)
    with cx.tx(because="Bind and enable smoke.gate") as tx:
        tx.stage(
            pipe,
            provider=pub.install.build,
            mandate="settle",
            expires_at="2028-06-01T00:00:00Z",
            enable=True,
        )

    run1 = cx.line("smoke.gate").run()
    assert run1.status == "succeeded"
    assert run1.outcome.counts is not None
    assert run1.outcome.counts.needs_attention is False
    assert run1.outcome.counts.refused == 0
    assert run1.outcome.counts.top_refusals == ()
    assert run1.gate_outcome is not None and run1.gate_outcome.status == "settled"

    adv57 = cx.get(_NullableAdvisory, "ADV-057")
    adv58 = cx.get(_NullableAdvisory, "ADV-058")
    adv59 = cx.get(_NullableAdvisory, "ADV-059")
    assert adv57.status == "not_imported"
    assert adv57.affected_since_date is None
    assert adv57.sla_due_date is None
    assert adv58.status == "version_safe"
    assert adv58.affected_since_date is None
    assert adv58.sla_due_date is None
    assert adv59.status == "affected"
    assert adv59.affected_since_date == "2027-01-24"
    assert adv59.sla_due_date == "2027-01-31"

    # Second tick: ADV-057 gains an SLA date while ADV-059 emits None (existing Claim preserved).
    feed.write_text(
        json.dumps(
            [
                {
                    "id": "ADV-057",
                    "status": "affected",
                    "affected_since_date": "2027-01-25",
                    "sla_due_date": "2027-02-01",
                },
                {
                    "id": "ADV-059",
                    "status": "affected",
                    "affected_since_date": None,
                    "sla_due_date": None,
                },
            ]
        ),
        encoding="utf-8",
    )
    run2 = cx.line("smoke.gate").run()
    assert run2.status == "succeeded"
    assert run2.outcome.counts is not None
    assert run2.outcome.counts.needs_attention is False
    assert run2.outcome.counts.refused == 0
    assert run2.outcome.counts.top_refusals == ()
    assert run2.gate_outcome is not None and run2.gate_outcome.status == "settled"

    adv57_after = cx.get(_NullableAdvisory, "ADV-057")
    adv59_after = cx.get(_NullableAdvisory, "ADV-059")
    assert adv57_after.status == "affected"
    assert adv57_after.affected_since_date == "2027-01-25"
    assert adv57_after.sla_due_date == "2027-02-01"
    assert adv59_after.affected_since_date == "2027-01-24"
    assert adv59_after.sla_due_date == "2027-01-31"


def test_workspace_file_capture_envelope_carries_relative_path(
    publisher: tuple[Any, Any, str, Any, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single-file workspace.file Capture envelopes record coordinate['relative_path']."""
    from cruxible_client.contracts.get_reads import GetRequest

    _http, client, instance_id, _reviewer, runtime = publisher
    workspace = tmp_path / "ws"
    (workspace / "feeds").mkdir(parents=True)
    host_api.attach_workspace(instance_id, str(workspace))
    manager = get_playbill_manager()
    operator = manager.provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(workspace.resolve()),)}),
    )

    feed = workspace / "feeds" / "current_tick.json"
    feed.write_text(
        json.dumps([{"id": "ADV-100", "status": "not_imported"}]),
        encoding="utf-8",
    )
    reducer = tmp_path / "path_parity_reducer.py"
    reducer.write_text(
        "import json\n\ndef reduce_advisories(feed):\n    return json.loads(feed.text)\n",
        encoding="utf-8",
    )

    cx = Cruxible._from_client(client, instance_id=instance_id, workspace=workspace)  # noqa: SLF001
    with cx.tx(because="Register advisory model for relative_path test") as tx:
        tx.schema(_NullableAdvisory)

    pipe = cx.pipeline(
        "smoke.path_parity",
        inputs=cx.file_input(
            "feed",
            path="feeds/current_tick.json",
            logical_source="release-tick",
            capture_contract="smoke.path_raw",
        ),
        outputs=_NullableAdvisory.emit(cx, role="normative"),
        fn=lambda feed: [],
    )
    with cx.tx(because="Stage smoke.path_parity") as tx:
        tx.stage(pipe)
    pub = pipe.publish_provider(reducer, fn="reduce_advisories", runtime_wheel=runtime)
    with cx.tx(because="Bind and enable smoke.path_parity using PublishResult directly") as tx:
        tx.stage(
            pipe,
            provider=pub,
            mandate="settle",
            expires_at="2028-06-01T00:00:00Z",
            enable=True,
        )

    run = cx.line("smoke.path_parity").run()
    assert run.status == "succeeded"
    assert run.run_id is not None

    sources = cx.run_source_captures(run.run_id)
    observed = [s for s in sources if s.grade == "observed"]
    assert len(observed) == 1
    assert observed[0].capture_id == observed[0].capture
    assert observed[0].source == "release-tick"
    assert observed[0].path == "feeds/current_tick.json"

    got = client.get(
        instance_id,
        request=GetRequest(ref=observed[0].capture_id, detail="proof", surface="sdk"),
    )
    assert isinstance(got.proof, dict)
    envelope = got.proof["envelope"]
    assert envelope["source"]["source_identity"] == "release-tick"
    assert envelope["source"]["coordinate"] == {
        "revision": "working",
        "relative_path": "feeds/current_tick.json",
    }


def test_provider_ref_coercion_and_run_source_capture_alias() -> None:
    """_coerce_provider_ref unwraps PublishResult/ProviderInstallResult and fails clearly."""
    from dataclasses import dataclass

    from cruxible_client.authoring.pipeline import _coerce_provider_ref
    from cruxible_client.authoring.sdk_types import RunSourceCapture
    from cruxible_client.contracts.provider_installation import ProviderInstallResult

    installed = ProviderInstallResult(
        installation_id="inst_1",
        provider_id="prov_1",
        status="ready",
        installed=True,
        registered=True,
        build="smoke-reducer/0.0.1",
    )

    @dataclass(frozen=True)
    class _FakePublishResult:
        install: ProviderInstallResult

    assert _coerce_provider_ref(None) is None
    assert _coerce_provider_ref("smoke-reducer/0.0.1") == "smoke-reducer/0.0.1"
    assert _coerce_provider_ref(installed) == "smoke-reducer/0.0.1"
    assert _coerce_provider_ref(_FakePublishResult(install=installed)) == "smoke-reducer/0.0.1"

    no_build = ProviderInstallResult(
        installation_id="inst_2",
        provider_id="prov_2",
        status="blocked",
        installed=False,
        registered=False,
        build=None,
    )
    with pytest.raises(PipelineError, match=r"no installed build"):
        _coerce_provider_ref(no_build)
    with pytest.raises(PipelineError, match=r"no installed build"):
        _coerce_provider_ref(_FakePublishResult(install=no_build))
    with pytest.raises(TypeError, match=r"PublishResult"):
        _coerce_provider_ref(42)

    cap = RunSourceCapture(capture="CAP-0123456789ab", digest="sha256:" + "0" * 64)
    assert cap.capture_id == "CAP-0123456789ab"
