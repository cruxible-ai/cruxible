"""Regression tests for Astra review findings on merged B0+B1+B2 (4 P1 + 2 P2).

Covers:
1. P1: C14 whole-run withholding in procedure_run_evidence when provenance is incomplete
   (readable node/source record paired with unreadable final consumption record).
2. P1: tx.stage(..., carry_lines=True, enable=True) only enables an explicit line_name and
   refuses ambiguous multi-line carry without enabling disabled sibling Lines.
3. P1: tx.stage(..., enable=True) populates tx.receipt before calling enable_line and reports
   succeeded vs remaining Line enablements when post-accept enablement fails.
4. P1: cli/inspect_export.py refuses symlinked .cruxible/inspect/ targets, writes 0600 temp
   files exclusively via dir_fd, and prunes only exporter-owned files.
5. P2: _subject_evidence uses bounded indexed ClaimType lookups rather than _live_predicates().
6. P2: Document body export includes the byte range in the filename and preserves continuation.
"""

from __future__ import annotations

import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Field, Subject, TxRefusalError, cite
from cruxible_client.advanced import PipelineError
from cruxible_client.contracts.capture_reads import BodyRestricted
from cruxible_client.contracts.get_reads import (
    ByteRange,
    GetBody,
    GetCoordinate,
    GetRequest,
    GetResult,
)
from cruxible_client.contracts.operational_reads import GetLineCard
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.cli.inspect_export import (
    INSPECT_MAX_FILES,
    export_json_payload,
)
from cruxible_core.cli.main import cli
from cruxible_core.exhaust.payloads import UnavailablePayload
from cruxible_core.runtime import host_api
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.service.discovery import get as discovery_get
from cruxible_core.service.discovery import runs as discovery_runs
from cruxible_core.storage.cas import BodyAccessContext
from tests.test_server.conftest import playbill_http  # noqa: F401
from tests.test_server.test_provider_installation import (  # noqa: F401
    installer_http,
)
from tests.test_server.test_provider_publish import publisher  # noqa: F401


class _ReviewItem(Subject):
    kind: ClassVar[str] = "rev.item"
    status: Annotated[
        Literal["open", "done"],
        Field(role="normative", permitted_roles=("normative", "observation")),
    ] = "open"


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
    )


def test_p1_run_evidence_withholds_whole_run_when_final_record_unavailable(
    publisher: tuple[Any, Any, str, Any, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Readable earlier node/source records must not leak when final consumption is unreadable."""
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
    feed = workspace / "feed.json"
    feed.write_text(json.dumps({"id": "r1", "status": "done"}), encoding="utf-8")

    reducer = tmp_path / "rev_red.py"
    reducer.write_text(
        "import json\n\n"
        "def reduce_feed(feed):\n"
        "    d = json.loads(feed.text)\n"
        "    return [{'id': d['id'], 'status': d['status']}]\n",
        encoding="utf-8",
    )

    cx = Cruxible._from_client(client, instance_id=instance_id, workspace=workspace)  # noqa: SLF001
    with cx.tx(because="Seed rev.item schema") as tx:
        tx.schema(_ReviewItem)
    pipe = cx.pipeline(
        "rev.run",
        inputs=cx.file_input(
            "feed",
            path="feed.json",
            capture_contract="rev.feed_raw",
            logical_source="rev.feed",
        ),
        outputs=_ReviewItem.emit(cx, role="normative"),
        fn=lambda feed: [],
    )
    with cx.tx(because="Stage rev.run") as tx:
        tx.stage(pipe)
    pub = pipe.publish_provider(reducer, fn="reduce_feed", runtime_wheel=runtime)
    with cx.tx(because="Bind rev.run line") as tx:
        tx.stage(
            pipe,
            provider=pub.install.build,
            mandate="settle",
            expires_at="2028-06-01T00:00:00Z",
            enable=True,
        )
    run = cx.line("rev.run").run()
    assert run.run_id

    instance = manager.get(instance_id)
    assert instance is not None
    coord = instance.accepted_coordinate()
    journal = discovery_runs.procedure_run_journal(instance)
    assert journal is not None
    (locator,) = journal.index.run_locators(
        discovery_runs.procedure_run_stream(instance), limit=1, run_id=run.run_id
    )[0]
    assert locator.final_payload_digest is not None

    real_run_payload = discovery_runs.run_payload

    def _corrupt_final_only(inst: Any, digest: str) -> Any:
        if digest == locator.final_payload_digest:
            return UnavailablePayload(digest=digest)
        return real_run_payload(inst, digest)

    monkeypatch.setattr(discovery_runs, "run_payload", _corrupt_final_only)

    # Unprivileged reader: whole-run fail-closed withholding (zero capture rows leaked).
    unpriv = discovery_runs.procedure_run_evidence(
        instance,
        coord,
        run.run_id,
        access=BodyAccessContext(
            principal_id="reader",
            can_read_body=True,
            can_read_restricted=False,
        ),
    )
    assert unpriv.captures == ()
    assert isinstance(unpriv.withheld, BodyRestricted)
    assert unpriv.withheld.provenance_unavailable is True

    # Privileged reader with can_read_restricted=True still sees surviving consumed captures.
    priv = discovery_runs.procedure_run_evidence(
        instance,
        coord,
        run.run_id,
        access=BodyAccessContext(
            principal_id="admin",
            can_read_body=True,
            can_read_restricted=True,
        ),
    )
    assert len(priv.captures) >= 1
    assert priv.withheld is None


def test_p1_targeted_succession_enable_does_not_enable_disabled_sibling_line(
    publisher: tuple[Any, Any, str, Any, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """enable=True on multi-line carry requires explicit line_name and leaves siblings disabled."""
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
    (workspace / "a.json").write_text(json.dumps({"id": "a1", "status": "done"}), encoding="utf-8")
    (workspace / "b.json").write_text(json.dumps({"id": "b1", "status": "done"}), encoding="utf-8")

    red_v1 = tmp_path / "sib_v1.py"
    red_v1.write_text(
        "import json\n\n"
        "def run_sib(feed):\n"
        "    d = json.loads(feed.text)\n"
        "    return [{'id': d['id'], 'status': d['status']}]\n",
        encoding="utf-8",
    )
    red_v2 = tmp_path / "sib_v2.py"
    red_v2.write_text(
        "import json\n\n"
        "def run_sib(feed):\n"
        "    d = json.loads(feed.text)\n"
        "    return [{'id': d['id'], 'status': 'done'}]\n",
        encoding="utf-8",
    )

    cx = Cruxible._from_client(client, instance_id=instance_id, workspace=workspace)  # noqa: SLF001
    with cx.tx(because="Seed rev.item schema") as tx:
        tx.schema(_ReviewItem)
    pipe_v1 = cx.pipeline(
        "rev.sib",
        inputs=cx.file_input(
            "feed",
            capture_contract="rev.sib_raw",
            logical_source="rev.sib",
        ),
        outputs=_ReviewItem.emit(cx, role="normative"),
        fn=lambda feed: [],
    )
    with cx.tx(because="Stage rev.sib v1") as tx:
        tx.stage(pipe_v1)
    pub1 = pipe_v1.publish_provider(red_v1, fn="run_sib", runtime_wheel=runtime)

    # Bind two sibling Lines: line_a enabled, line_b deliberately disabled.
    with cx.tx(because="Bind line_a and line_b") as tx:
        tx.stage(
            pipe_v1,
            provider=pub1.install.build,
            line_name="rev.line_a",
            parameters={"path": "a.json"},
            enable=True,
        )
        tx.stage(
            pipe_v1,
            provider=pub1.install.build,
            line_name="rev.line_b",
            parameters={"path": "b.json"},
            enable=False,
        )
    line_b_before = cx.get("Line:rev.line_b").value
    assert isinstance(line_b_before, GetLineCard)
    assert not any(e.state == "running" for e in line_b_before.enablements)

    pipe_v2 = cx.pipeline(
        "rev.sib",
        inputs=cx.file_input(
            "feed",
            capture_contract="rev.sib_raw",
            logical_source="rev.sib",
        ),
        outputs=_ReviewItem.emit(cx, role="normative"),
        fn=lambda feed: [],
        description="v2 sibling carry",
    )
    pub2 = pipe_v2.publish_provider(red_v2, fn="run_sib", runtime_wheel=runtime)

    # Ambiguous enable=True without line_name across 2 carried Lines must refuse client-side.
    with pytest.raises(PipelineError, match="ambiguous across multiple carried Lines"):
        with cx.tx(because="Ambiguous enable on 2 carried lines") as tx:
            tx.stage(pipe_v2, carry_lines=True, enable=True)

    # Explicit line_name="rev.line_a" enables ONLY rev.line_a, leaving rev.line_b disabled.
    with cx.tx(because="Targeted succession enabling only rev.line_a") as tx:
        tx.stage(
            pipe_v2,
            provider=pub2.install.build,
            carry_lines=True,
            line_name="rev.line_a",
            enable=True,
        )
    line_a_after = cx.get("Line:rev.line_a").value
    line_b_after = cx.get("Line:rev.line_b").value
    assert isinstance(line_a_after, GetLineCard)
    assert isinstance(line_b_after, GetLineCard)
    assert any(e.state == "running" for e in line_a_after.enablements)
    assert not any(e.state == "running" for e in line_b_after.enablements)


def test_p1_enable_line_failure_preserves_accepted_tx_receipt_and_reports_progress(
    publisher: tuple[Any, Any, str, Any, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When enable_line fails after commit, tx.receipt is populated and error names remaining."""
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
    (workspace / "f.json").write_text(json.dumps({"id": "e1", "status": "done"}), encoding="utf-8")
    red = tmp_path / "en_red.py"
    red.write_text(
        "import json\n\n"
        "def run_en(feed):\n"
        "    d = json.loads(feed.text)\n"
        "    return [{'id': d['id'], 'status': d['status']}]\n",
        encoding="utf-8",
    )

    cx = Cruxible._from_client(client, instance_id=instance_id, workspace=workspace)  # noqa: SLF001
    with cx.tx(because="Seed rev.item schema") as tx:
        tx.schema(_ReviewItem)
    pipe = cx.pipeline(
        "rev.en",
        inputs=cx.file_input(
            "feed",
            capture_contract="rev.en_raw",
            logical_source="rev.en",
        ),
        outputs=_ReviewItem.emit(cx, role="normative"),
        fn=lambda feed: [],
    )
    with cx.tx(because="Stage rev.en") as tx:
        tx.stage(pipe)
    pub = pipe.publish_provider(red, fn="run_en", runtime_wheel=runtime)

    real_enable = client.enable_line

    def _fail_second(inst_id: str, lname: str, **kwargs: Any) -> Any:
        if lname == "rev.en_two":
            raise RuntimeError("simulated transport failure on second line")
        return real_enable(inst_id, lname, **kwargs)

    monkeypatch.setattr(client, "enable_line", _fail_second)

    tx_handle: Any = None
    with pytest.raises(TxRefusalError) as exc_info:
        with cx.tx(because="Bind two lines where second enable fails") as tx:
            tx_handle = tx
            tx.stage(
                pipe,
                provider=pub.install.build,
                line_name="rev.en_one",
                parameters={"path": "f.json"},
                enable=True,
            )
            tx.stage(
                pipe,
                provider=pub.install.build,
                line_name="rev.en_two",
                parameters={"path": "f.json"},
                enable=True,
            )

    assert tx_handle is not None and tx_handle.receipt is not None
    assert tx_handle.receipt.status == "accepted"
    assert tx_handle.receipt.coordinate is not None
    msg = str(exc_info.value)
    assert "tx.receipt is populated" in msg
    assert "Enabled: ['rev.en_one']" in msg
    assert "remaining: ['rev.en_two']" in msg
    assert exc_info.value.repair_line == "cruxible line enable rev.en_two"


def test_p1_inspect_export_refuses_symlinks_uses_0600_and_prunes_only_owned_files(
    tmp_path: Path,
) -> None:
    """inspect_export must fail closed on symlinks, create 0600 files, and spare user files."""
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_sentinel = outside / "precious.json"
    outside_sentinel.write_text('{"keep": true}\n', encoding="utf-8")

    # 1. Symlinked .cruxible/inspect -> refuses without writing or pruning outside directory.
    ws_sym = tmp_path / "ws_sym"
    (ws_sym / ".cruxible").mkdir(parents=True)
    os.symlink(outside, ws_sym / ".cruxible" / "inspect")
    with pytest.raises(OSError):
        export_json_payload({"big": "x" * 100}, workspace=ws_sym, category="query", slug="probe")
    assert outside_sentinel.is_file()
    assert not (outside / "query").exists()

    # 2. Normal workspace: files are 0600, and pruning spares user-placed files.
    ws = tmp_path / "ws_real"
    (ws / ".cruxible" / "inspect" / "query").mkdir(parents=True)
    user_file = ws / ".cruxible" / "inspect" / "query" / "user-notes.txt"
    user_file.write_text("user owned\n", encoding="utf-8")

    first = export_json_payload({"i": 0}, workspace=ws, category="query", slug="item-000")
    first_path = ws / first["exported_to"]
    assert stat.S_IMODE(first_path.stat().st_mode) == 0o600

    for idx in range(1, INSPECT_MAX_FILES + 5):
        export_json_payload({"i": idx}, workspace=ws, category="query", slug=f"item-{idx:03d}")

    # Oldest exporter-owned files were pruned, newest survive, and user_file is untouched.
    assert not first_path.exists()
    assert (
        ws / ".cruxible" / "inspect" / "query" / f"item-{INSPECT_MAX_FILES + 4:03d}.json"
    ).is_file()
    assert user_file.is_file()
    assert user_file.read_text(encoding="utf-8") == "user owned\n"


def test_p2_subject_evidence_avoids_full_vocabulary_scan(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_subject_evidence must not call _live_predicates() yet still preserve collision rules."""
    client, instance_id, _ = playbill_http
    ws = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, ws)
    src = ws / "notes.txt"
    src.write_text("evidence line\n", encoding="utf-8")
    with cx.tx(because="Seed rev.item and one subject") as tx:
        tx.schema(_ReviewItem)
        tx.put(_ReviewItem(id="s1", status="open"), cite=cite(src, whole=True))

    def _forbid_full_scan(_projection: Any) -> frozenset[str]:
        raise AssertionError("_subject_evidence must not scan all live predicates")

    monkeypatch.setattr(discovery_get, "_live_predicates", _forbid_full_scan)

    manager = get_playbill_manager()
    instance = manager.get(instance_id)
    assert instance is not None
    res = discovery_get.service_playbill_get(
        instance,
        request=GetRequest(ref="rev.item/s1", detail="evidence"),
        access=BodyAccessContext(
            principal_id="reader",
            can_read_body=True,
            can_read_restricted=False,
        ),
    )
    assert res.evidence is not None
    assert len(res.evidence.captures) >= 1
    assert any("status" in cap.fields for cap in res.evidence.captures)


def test_p2_document_body_range_export_uses_range_slug_and_prints_continuation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exporting consecutive >8 KiB Document body ranges must not overwrite or drop continuation."""
    ws = tmp_path / "ws"
    (ws / ".cruxible").mkdir(parents=True)
    monkeypatch.chdir(ws)

    def _fake_server_call(fn: Any, **_kwargs: Any) -> GetResult:
        class _FakeClient:
            def get(self, _instance_id: str, *, request: GetRequest) -> GetResult:
                start = request.range.start if request.range else 0
                end = request.range.end if request.range else 9000
                chunk = ("A" if start == 0 else "B") * (end - start)
                return GetResult(
                    ref="Document:docs/big.txt",
                    kind="document",
                    detail="body",
                    coordinate=GetCoordinate(
                        git_oid="a" * 12,
                        generation=1,
                    ),
                    evaluation_time=datetime(2026, 12, 10, tzinfo=UTC),
                    body=GetBody(
                        document="Document:docs/big.txt",
                        media_type="text/plain",
                        size=25000,
                        body_digest="sha256:" + "4" * 64,
                        range=ByteRange(start=start, end=end),
                        text=chunk,
                    ),
                )

        return fn(_FakeClient(), "inst_test")

    monkeypatch.setattr("cruxible_core.cli.commands.read_commands._server_call", _fake_server_call)

    runner = CliRunner()
    r1 = runner.invoke(
        cli, ["get", "Document:docs/big.txt", "--detail", "body", "--range", "0:9000"]
    )
    assert r1.exit_code == 0, r1.output
    assert "0-9000.txt" in r1.output
    assert "--range 9000:18000" in r1.output

    r2 = runner.invoke(
        cli, ["get", "Document:docs/big.txt", "--detail", "body", "--range", "9000:18000"]
    )
    assert r2.exit_code == 0, r2.output
    assert "9000-18000.txt" in r2.output
    assert "--range 18000:25000" in r2.output

    doc_dir = ws / ".cruxible" / "inspect" / "documents"
    p1 = doc_dir / "Document_docs_big.txt.body.0-9000.txt"
    p2 = doc_dir / "Document_docs_big.txt.body.9000-18000.txt"
    assert p1.is_file() and p1.read_text(encoding="utf-8") == "A" * 9000
    assert p2.is_file() and p2.read_text(encoding="utf-8") == "B" * 9000
