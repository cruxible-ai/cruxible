"""Wave 3 F6.4: state_input baseline reuse & typed source_input admission bridge.

Proves on unmodified cruxible-provider-runtime==0.6.0:
1. Governed `snapshot` SourceRegistration -> `cx.source_input(source_id=...)` runs with
   no workspace file on disk, preserves the derived-Claim law, avoids false
   `line_input_missing` in `next`, and fails closed when retired.
2. Governed `remote` SourceRegistration -> `cx.admit_source_capture(...)` enforces
   origin matching, freshness (`max_age`), byte budgets, materialization (`never_materialize`),
   and observed-only CaptureContracts; missing/stale observations fail closed at admission;
   valid observations settle derived Claims; direct `source_input(capture_contract=...)`
   (without `source_id`) runs cleanly on direct Procedure execution.
3. Governed `workspace` SourceRegistration + `cx.state_input(query=...)` baseline reuse:
   a reviewed data-only baseline Claim change updates the settled output for the next
   routine input under the original provider build and live Mandate with zero rebuild
   and zero re-approval, and retiring the workspace Source fails closed.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

import pytest

from cruxible_client import Cruxible, Field, Subject
from cruxible_client.advanced import PipelineError
from cruxible_client.contracts._capture_decodings import (
    CaptureDecoding,
    CaptureDecodingLimits,
)
from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.authoring.inputs import (
    CaptureContractInput,
    ContractInput,
    QueryDefinitionInput,
    SourceInput,
)
from cruxible_client.contracts.capture_contract_inputs import (
    CaptureContractInputRecord,
    lower_capture_contract_input,
)
from cruxible_client.contracts.captures import (
    CaptureRetentionErasurePolicy,
    name_capture_contract,
)
from cruxible_client.contracts.query.definitions import QueryDefinitionSpec
from cruxible_client.contracts.query.grammar import (
    QueryClaimValueRef,
    QueryEntry,
    QueryProjection,
    QueryProjectionField,
)
from cruxible_client.contracts.sources import (
    RemoteSourceSpec,
    SnapshotSourceSpec,
    WorkspaceSourceSpec,
)
from cruxible_client.errors import CoreError
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.cli.provider_publish import RUNTIME_PYTHON_ENV
from cruxible_core.runtime import host_api
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from tests.test_server.test_playbill_sdk_demo_world import _approve_and_activate
from tests.test_server.test_provider_publish import (  # noqa: F401 (fixtures)
    _OfflineWheelhouse,
    offline_installer_http,
    offline_wheelhouse,
)

pytestmark = pytest.mark.executor_only


class F64Advisory(Subject):
    """Security advisory subject."""

    kind = "sec.advisory"
    slug: Annotated[str, Field(key=True, min_len=1, max_len=64)]
    status: Annotated[
        Literal["affected", "not_affected"],
        Field(role="observation", contracts=("sec.raw_feed",)),
    ]


class F64Baseline(Subject):
    """Governed component baseline threshold."""

    kind = "sec.baseline"
    component: Annotated[str, Field(key=True, min_len=1, max_len=64)]
    min_major: Annotated[int, Field(min=1, max=100, role="normative")]


def _setup_world(
    offline_http: tuple[Any, str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, CruxibleClient, str, Any, Path, Cruxible]:
    monkeypatch.setenv(RUNTIME_PYTHON_ENV, sys.executable)
    http, instance_id, reviewer = offline_http
    client = CruxibleClient(base_url="http://cruxible")
    client._client = http  # type: ignore[assignment]  # noqa: SLF001
    workspace = tmp_path / "f64_workspace"
    (workspace / "feeds").mkdir(parents=True)
    host_api.attach_workspace(instance_id, str(workspace))
    manager = get_playbill_manager()
    operator = manager.provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(workspace.resolve()),)}),
    )
    cx = Cruxible._from_client(  # noqa: SLF001
        client,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime.now(UTC),
    )
    for entry in client.list_proposals(instance_id, status="open").entries:
        if entry.accepted_generation is None:
            _approve_and_activate(http, instance_id, reviewer, entry.proposal_id)

    with cx.tx(because="Seed F6.4 advisory & baseline vocabulary.", accept="never") as vocab_tx:
        vocab_tx.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="sec.raw_feed",
                    shape="http_response",
                    grade="observed",
                    max_bytes=4096,
                ),
            )
        )
        vocab_tx.schema(F64Advisory)
    assert vocab_tx.receipt is not None and vocab_tx.receipt.proposal_id is not None, (
        vocab_tx.receipt
    )
    _approve_and_activate(http, instance_id, reviewer, vocab_tx.receipt.proposal_id)
    cx.refresh()
    return http, client, instance_id, reviewer, workspace, cx


def _publish_offline(
    pipe: Any,
    reducer_file: Path,
    wheelhouse: _OfflineWheelhouse,
    http: Any,
    instance_id: str,
    reviewer: Any,
) -> Any:
    pub = pipe.publish_provider(
        reducer_file,
        runtime_wheel=wheelhouse.runtime_wheel,
        dependency_wheels=wheelhouse.runtime_deps,
        build_dependency_wheels=wheelhouse.build_deps,
        offline=True,
    )
    assert pub.install is not None
    if pub.install.proposal_id is not None:
        _approve_and_activate(http, instance_id, reviewer, pub.install.proposal_id)
    return pub


def _register_source(
    cx: Cruxible,
    http: Any,
    instance_id: str,
    reviewer: Any,
    *,
    source_id: str,
    spec: WorkspaceSourceSpec | SnapshotSourceSpec | RemoteSourceSpec,
    media_type: str = "application/json",
    rationale: str,
) -> None:
    with cx.tx(because=rationale, accept="never") as tx:
        tx.add_definitions(
            SourceInput(
                kind="source",
                source_id=source_id,
                spec=spec,
                media_type=media_type,
            )
        )
    assert tx.receipt is not None and tx.receipt.proposal_id is not None, tx.receipt
    _approve_and_activate(http, instance_id, reviewer, tx.receipt.proposal_id)
    cx.refresh()


def _retire_source(
    cx: Cruxible,
    http: Any,
    instance_id: str,
    reviewer: Any,
    *,
    source_id: str,
) -> None:
    with cx.tx(because=f"Retire Source:{source_id}.", accept="never") as tx:
        tx.add_definitions(SourceInput(kind="source", source_id=source_id, retire=True))
    assert tx.receipt is not None and tx.receipt.proposal_id is not None, tx.receipt
    _approve_and_activate(http, instance_id, reviewer, tx.receipt.proposal_id)
    cx.refresh()


def _advisory_status_by_slug(cx: Cruxible) -> dict[str, str]:
    return {
        str(row["slug"]): str(row["status"])
        for row in cx.query("sec.advisory", select=("slug", "status")).rows
    }


@pytest.mark.parametrize("offline_installer_http", [True], indirect=True)
def test_snapshot_source_bridge_and_retirement_fail_closed(
    offline_installer_http: tuple[Any, str, Any],  # noqa: F811
    offline_wheelhouse: _OfflineWheelhouse,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Snapshot SourceRegistration runs with zero workspace file, avoids line_input_missing,
    preserves the derived-Claim law, and fails closed once retired."""

    http, client, instance_id, reviewer, _workspace, cx = _setup_world(
        offline_installer_http, tmp_path, monkeypatch
    )
    payload_bytes = json.dumps({"items": [{"slug": "ADV-SNAP-1", "status": "affected"}]}).encode(
        "utf-8"
    )
    cas_obj = client.upload_cas_bytes(instance_id, payload_bytes)
    _register_source(
        cx,
        http,
        instance_id,
        reviewer,
        source_id="snap-advisories",
        spec=SnapshotSourceSpec(
            body_digest=cas_obj.digest,
            byte_length=len(payload_bytes),
            label="advisories.json",
        ),
        rationale="Register detached snapshot Source in universal CAS.",
    )

    def _build_snap_pipe() -> Any:
        return cx.pipeline(
            "sec.snap_triage",
            inputs=cx.source_input(
                "feed",
                source_id="snap-advisories",
                capture_contract="sec.raw_feed",
            ),
            outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
            description="Reduce detached CAS snapshot source into advisory Claims.",
            rationale="Author snapshot-backed pipeline.",
        )

    pipe = _build_snap_pipe()
    with cx.tx(because="Preview snapshot-backed pipeline.", dry_run=True) as prev_tx:
        prev_tx.stage(pipe)
    assert prev_tx.receipt is not None and prev_tx.receipt.status in (
        "would_accept",
        "would_await_approval",
    )
    with cx.tx(because="Author snapshot-backed pipeline.", accept="never") as pipe_tx:
        pipe_tx.stage(pipe)
    assert pipe_tx.receipt is not None and pipe_tx.receipt.proposal_id is not None, pipe_tx.receipt
    _approve_and_activate(http, instance_id, reviewer, pipe_tx.receipt.proposal_id)
    cx.refresh()

    # Snapshot source_input compiles to native ReadNode(source_id=...) with no sentinel.
    snap_inst = get_playbill_manager().get(instance_id)
    snap_raw = snap_inst.blob_at(
        snap_inst.accepted_coordinate().git_oid, "procedures/sec.snap_triage.json"
    )
    assert snap_raw is not None
    assert b"__cruxible_source__" not in snap_raw
    snap_doc = json.loads(snap_raw)
    assert "read_file" not in snap_doc["definition"].get("slots", {})
    assert any(
        n.get("kind") == "read" and n.get("source_id") == "snap-advisories"
        for n in snap_doc["definition"]["nodes"]
    )
    assert "source_bindings" not in snap_doc["definition"]["annotations"]["cruxible_pipeline_v1"]
    # Source-backed pipeline is NOT misclassified as state-only: no cruxible_observed_at field.
    in_contract_raw = snap_inst.blob_at(
        snap_inst.accepted_coordinate().git_oid, "contracts/sec.snap_triage.in/v1.json"
    )
    assert in_contract_raw is not None
    in_contract_doc = json.loads(in_contract_raw)
    assert "cruxible_observed_at" not in in_contract_doc["fields"]

    reducer_file = tmp_path / "snap_reducer.py"
    reducer_file.write_text(
        """def reduce(feed):
    data = feed.json()
    return [{"slug": row["slug"], "status": row["status"]} for row in data["items"]]
""",
        encoding="utf-8",
    )
    pub = _publish_offline(
        _build_snap_pipe(), reducer_file, offline_wheelhouse, http, instance_id, reviewer
    )
    cx.refresh()

    with cx.tx(because="Bind snapshot Line.", accept="never") as bind_tx:
        bind_tx.stage(
            _build_snap_pipe(),
            line_name="sec.snap_line",
            provider=pub,
            mandate="settle",
            allow_create=True,
        )
    assert bind_tx.receipt is not None and bind_tx.receipt.proposal_id is not None, bind_tx.receipt
    _approve_and_activate(http, instance_id, reviewer, bind_tx.receipt.proposal_id)
    cx.refresh()

    # Non-workspace snapshot Source must NEVER trigger false line_input_missing in next.
    next_res = cx.next()
    missing_items = [
        item for item in next_res.items if getattr(item, "kind", None) == "line_input_missing"
    ]
    assert missing_items == [], missing_items

    # Run Line without any workspace file on disk; settles derived Claims directly.
    run = cx.line("sec.snap_line").run()
    assert run.status == "succeeded", run.outcome
    assert run.gate_outcome is not None
    assert run.gate_outcome.status == "settled"
    assert run.gate_outcome.written_coordinate is not None
    assert _advisory_status_by_slug(cx) == {"ADV-SNAP-1": "affected"}

    # Retiring the snapshot SourceRegistration fails closed on the next run.
    _retire_source(cx, http, instance_id, reviewer, source_id="snap-advisories")
    after_retire = cx.line("sec.snap_line").run()
    assert after_retire.status == "admission_refused"
    assert after_retire.outcome.terminal is not None
    assert after_retire.outcome.terminal.code == "trigger_capture_unavailable"


@pytest.mark.parametrize("offline_installer_http", [True], indirect=True)
def test_remote_source_bridge_origin_freshness_budget_and_direct_capture_input(
    offline_installer_http: tuple[Any, str, Any],  # noqa: F811
    offline_wheelhouse: _OfflineWheelhouse,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Remote SourceRegistration enforces origin, freshness, budget, materialization,
    and observed-grade laws; direct source_input(capture_contract=...) runs end-to-end."""

    http, client, instance_id, reviewer, _workspace, cx = _setup_world(
        offline_installer_http, tmp_path, monkeypatch
    )
    # Seed negative-case CaptureContracts: never_materialize and derived.
    nomat_cc = name_capture_contract(
        lower_capture_contract_input(
            CaptureContractInputRecord(
                name="sec.nomat_feed",
                shape="http_response",
                grade="observed",
            )
        ).model_copy(
            update={
                "retention_erasure_policy": CaptureRetentionErasurePolicy(
                    body_retention="never_materialize",
                    erasure="prohibited",
                    selector_privacy="direct_allowed",
                )
            }
        )
    )
    with cx.tx(
        because="Seed negative-case CaptureContracts for F6.4 checks.",
        accept="never",
    ) as neg_tx:
        neg_tx.add_definitions(
            CaptureContractInput(kind="capture_contract", capture_contract=nomat_cc),
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="sec.derived_not_source",
                    shape="procedure_output",
                    grade="derived",
                    decoding=CaptureDecoding(
                        format="json",
                        limits=CaptureDecodingLimits(decoded_bytes=4096, depth=8, records=64),
                    ),
                ),
            ),
        )
    assert neg_tx.receipt is not None and neg_tx.receipt.proposal_id is not None, neg_tx.receipt
    _approve_and_activate(http, instance_id, reviewer, neg_tx.receipt.proposal_id)
    cx.refresh()

    _register_source(
        cx,
        http,
        instance_id,
        reviewer,
        source_id="remote-advisories",
        spec=RemoteSourceSpec(
            uri="https://feeds.example.com/advisories.json",
            provider="example_feed",
        ),
        rationale="Register remote advisory feed Source.",
    )

    # never_materialize and derived CaptureContracts refuse at pipeline synthesis time.
    with pytest.raises(PipelineError, match="never_materialize"):
        cx.pipeline(
            "sec.bad_nomat",
            inputs=cx.source_input(
                "feed", source_id="remote-advisories", capture_contract="sec.nomat_feed"
            ),
            outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
        ).plan()
    with pytest.raises(PipelineError, match="derived"):
        cx.pipeline(
            "sec.bad_derived",
            inputs=cx.source_input(
                "feed", source_id="remote-advisories", capture_contract="sec.derived_not_source"
            ),
            outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
        ).plan()

    # never_materialize and derived CaptureContracts also refuse at daemon admission time.
    with pytest.raises(CoreError, match="never_materialize"):
        cx.admit_source_capture(
            "remote-advisories",
            capture_contract="sec.nomat_feed",
            content=b'{"items": []}',
        )
    with pytest.raises(CoreError, match="derived"):
        cx.admit_source_capture(
            "remote-advisories",
            capture_contract="sec.derived_not_source",
            content=b'{"items": []}',
        )

    # Origin spoofing and over-budget observations refuse cleanly at daemon admission time.
    with pytest.raises(CoreError, match="origin"):
        cx.admit_source_capture(
            "remote-advisories",
            capture_contract="sec.raw_feed",
            content=b'{"items": []}',
            uri="https://evil.attacker.example/spoof.json",
        )
    with pytest.raises(CoreError, match="max_bytes"):
        cx.admit_source_capture(
            "remote-advisories",
            capture_contract="sec.raw_feed",
            content=b"x" * 5000,
        )

    # Author remote-backed pipeline with max_age=PT60S freshness gate.
    def _build_remote_pipe() -> Any:
        return cx.pipeline(
            "sec.remote_triage",
            inputs=cx.source_input(
                "feed",
                source_id="remote-advisories",
                capture_contract="sec.raw_feed",
                max_age="PT60S",
            ),
            outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
            description="Reduce governed remote Source into advisory Claims.",
            rationale="Author remote-backed pipeline.",
        )

    pipe = _build_remote_pipe()
    with cx.tx(because="Preview remote-backed pipeline.", dry_run=True) as prev_tx:
        prev_tx.stage(pipe)
    assert prev_tx.receipt is not None and prev_tx.receipt.status in (
        "would_accept",
        "would_await_approval",
    )
    with cx.tx(because="Author remote-backed pipeline.", accept="never") as pipe_tx:
        pipe_tx.stage(pipe)
    assert pipe_tx.receipt is not None and pipe_tx.receipt.proposal_id is not None, pipe_tx.receipt
    _approve_and_activate(http, instance_id, reviewer, pipe_tx.receipt.proposal_id)
    cx.refresh()

    # Remote source_input compiles to native ReadNode(source_id=...) with no sentinel.
    rem_inst = get_playbill_manager().get(instance_id)
    rem_raw = rem_inst.blob_at(
        rem_inst.accepted_coordinate().git_oid, "procedures/sec.remote_triage.json"
    )
    assert rem_raw is not None
    assert b"__cruxible_source__" not in rem_raw
    rem_doc = json.loads(rem_raw)
    assert "read_file" not in rem_doc["definition"].get("slots", {})
    assert any(
        n.get("kind") == "read"
        and n.get("source_id") == "remote-advisories"
        and n.get("source_class") == "remote"
        for n in rem_doc["definition"]["nodes"]
    )
    assert "source_bindings" not in rem_doc["definition"]["annotations"]["cruxible_pipeline_v1"]

    reducer_file = tmp_path / "remote_reducer.py"
    reducer_file.write_text(
        """def reduce(feed):
    data = feed.json()
    return [{"slug": row["slug"], "status": row["status"]} for row in data["items"]]
""",
        encoding="utf-8",
    )
    pub = _publish_offline(
        _build_remote_pipe(), reducer_file, offline_wheelhouse, http, instance_id, reviewer
    )
    cx.refresh()

    with cx.tx(because="Bind remote Line.", accept="never") as bind_tx:
        bind_tx.stage(
            _build_remote_pipe(),
            line_name="sec.remote_line",
            provider=pub,
            mandate="settle",
            allow_create=True,
        )
    assert bind_tx.receipt is not None and bind_tx.receipt.proposal_id is not None, bind_tx.receipt
    _approve_and_activate(http, instance_id, reviewer, bind_tx.receipt.proposal_id)
    cx.refresh()

    # 1. Missing observation refuses cleanly.
    missing_run = cx.line("sec.remote_line").run()
    assert missing_run.status == "admission_refused"
    assert missing_run.outcome.terminal is not None
    assert missing_run.outcome.terminal.code == "trigger_capture_unavailable"

    # 2. Stale observation older than PT60S refuses cleanly with trigger_capture_stale.
    stale_time = datetime.now(UTC) - timedelta(minutes=10)
    stale_admit = cx.admit_source_capture(
        "remote-advisories",
        capture_contract="sec.raw_feed",
        content=json.dumps({"items": [{"slug": "ADV-STALE", "status": "affected"}]}),
        observed_at=stale_time,
    )
    assert stale_admit.source_id == "remote-advisories"
    stale_run = cx.line("sec.remote_line").run()
    assert stale_run.status == "admission_refused"
    assert stale_run.outcome.terminal is not None
    assert stale_run.outcome.terminal.code == "trigger_capture_stale"

    # 3. Fresh valid observation from matching origin settles derived Claims.
    fresh_admit = cx.admit_source_capture(
        "remote-advisories",
        capture_contract="sec.raw_feed",
        content=json.dumps({"items": [{"slug": "ADV-REM-1", "status": "affected"}]}),
        uri="https://feeds.example.com/v2/advisories.json",
    )
    assert fresh_admit.source_class == "remote"
    ok_run = cx.line("sec.remote_line").run()
    assert ok_run.status == "succeeded", ok_run.outcome
    assert ok_run.gate_outcome is not None
    assert ok_run.gate_outcome.status == "settled"
    assert _advisory_status_by_slug(cx)["ADV-REM-1"] == "affected"

    # 4. Direct source_input(capture_contract=...) (no source_id) works on direct Procedure runs.
    cx.refresh()
    direct_pipe = cx.pipeline(
        "sec.direct_triage",
        inputs=cx.source_input("feed", capture_contract="sec.raw_feed"),
        outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
        description="Direct capture-input pipeline without source_id.",
        rationale="Author direct capture-input pipeline.",
    )
    with cx.tx(because="Preview direct capture-input pipeline.", dry_run=True) as dp_prev:
        dp_prev.stage(direct_pipe)
    assert dp_prev.receipt is not None and dp_prev.receipt.status in (
        "would_accept",
        "would_await_approval",
    )
    with cx.tx(because="Author direct capture-input pipeline.", accept="never") as dp_tx:
        dp_tx.stage(direct_pipe)
    assert dp_tx.receipt is not None and dp_tx.receipt.proposal_id is not None, dp_tx.receipt
    _approve_and_activate(http, instance_id, reviewer, dp_tx.receipt.proposal_id)
    cx.refresh()

    _publish_offline(direct_pipe, reducer_file, offline_wheelhouse, http, instance_id, reviewer)

    direct_admit = cx.admit_source_capture(
        "remote-advisories",
        capture_contract="sec.raw_feed",
        content=json.dumps({"items": [{"slug": "ADV-DIRECT-1", "status": "not_affected"}]}),
    )
    direct_run = client.run_procedure(
        instance_id,
        "sec.direct_triage",
        input={"feed": direct_admit.capture_digest},
        evaluation_time=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    )
    assert direct_run.status == "succeeded", direct_run
    assert direct_run.gate_outcome is not None
    assert direct_run.gate_outcome.status == "review_required"
    assert direct_run.gate_outcome.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, direct_run.gate_outcome.proposal_id)
    assert _advisory_status_by_slug(cx)["ADV-DIRECT-1"] == "not_affected"


@pytest.mark.parametrize("offline_installer_http", [True], indirect=True)
def test_state_input_baseline_reuse_without_rebuild_or_reapproval(
    offline_installer_http: tuple[Any, str, Any],  # noqa: F811
    offline_wheelhouse: _OfflineWheelhouse,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Data-only baseline Claim update changes settled output for the next routine input
    with the original provider build and live Mandate still active (zero rebuild/re-approval)."""

    http, client, instance_id, reviewer, workspace, cx = _setup_world(
        offline_installer_http, tmp_path, monkeypatch
    )
    # Seed baseline SubjectKind + QueryDefinition + initial baseline Claim.
    with cx.tx(
        because="Seed baseline SubjectKind and active_baselines Query.",
        accept="never",
    ) as base_tx:
        base_tx.schema(F64Baseline)
        base_tx.add_definitions(
            ContractInput(
                kind="contract",
                name="sec.baseline_row",
                version=1,
                fields={
                    "component": "string{min_len: 1, max_len: 64}",
                    "min_major": "int{min: 1, max: 100}",
                },
                description="Projected baseline threshold row.",
            ),
            QueryDefinitionInput(
                kind="query_definition",
                query_definition=QueryDefinitionSpec(
                    identity=ArtifactIdentity(kind="QueryDefinition", name="sec.active_baselines"),
                    entry=QueryEntry(binding="b", subject_kinds=("sec.baseline",)),
                    result_binding="b",
                    projection=QueryProjection(
                        fields=(
                            QueryProjectionField(
                                name="component",
                                value=QueryClaimValueRef(
                                    binding="b", predicate="sec.baseline.component"
                                ),
                            ),
                            QueryProjectionField(
                                name="min_major",
                                value=QueryClaimValueRef(
                                    binding="b", predicate="sec.baseline.min_major"
                                ),
                            ),
                        )
                    ),
                    row_contract="sec.baseline_row@1",
                ),
            ),
        )
    assert base_tx.receipt is not None and base_tx.receipt.proposal_id is not None, base_tx.receipt
    _approve_and_activate(http, instance_id, reviewer, base_tx.receipt.proposal_id)
    cx.refresh()

    # Seed initial baseline: openssl requires major >= 3.
    with cx.tx(
        because="Initial governed baseline: openssl min_major=3.",
        accept="never",
    ) as seed_tx:
        seed_tx.put_raw("sec.baseline", "openssl", min_major=3)
    assert seed_tx.receipt is not None and seed_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer, seed_tx.receipt.proposal_id)

    # Register workspace SourceRegistration pointing at feeds/current.json.
    feed_file = workspace / "feeds" / "current.json"
    feed_file.write_text(
        json.dumps(
            {"items": [{"slug": "ADV-OSSL-1", "component": "openssl", "observed_major": 3}]}
        ),
        encoding="utf-8",
    )
    _register_source(
        cx,
        http,
        instance_id,
        reviewer,
        source_id="ws-current-feed",
        spec=WorkspaceSourceSpec(path="feeds/current.json"),
        rationale="Register workspace current advisory feed Source.",
    )

    def _build_base_pipe() -> Any:
        return cx.pipeline(
            "sec.baseline_triage",
            inputs=[
                cx.source_input(
                    "feed",
                    source_id="ws-current-feed",
                    capture_contract="sec.raw_feed",
                ),
                cx.state_input(
                    "baselines",
                    query="sec.active_baselines",
                ),
            ],
            outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
            description="Evaluate advisory feed against governed state_input baselines.",
            rationale="Author baseline-aware triage pipeline.",
        )

    pipe = _build_base_pipe()
    with cx.tx(because="Preview baseline-aware triage pipeline.", dry_run=True) as prev_tx:
        prev_tx.stage(pipe)
    assert prev_tx.receipt is not None and prev_tx.receipt.status in (
        "would_accept",
        "would_await_approval",
    )
    with cx.tx(because="Author baseline-aware triage pipeline.", accept="never") as pipe_tx:
        pipe_tx.stage(pipe)
    assert pipe_tx.receipt is not None and pipe_tx.receipt.proposal_id is not None, pipe_tx.receipt
    _approve_and_activate(http, instance_id, reviewer, pipe_tx.receipt.proposal_id)
    cx.refresh()

    reducer_file = tmp_path / "baseline_reducer.py"
    reducer_file.write_text(
        """def reduce(feed, baselines):
    thresholds = {row["component"]: row["min_major"] for row in baselines}
    data = feed.json()
    out = []
    for item in data["items"]:
        min_major = thresholds.get(item["component"], 1)
        status = "affected" if item["observed_major"] < min_major else "not_affected"
        out.append({"slug": item["slug"], "status": status})
    return out
""",
        encoding="utf-8",
    )
    pub = _publish_offline(
        _build_base_pipe(), reducer_file, offline_wheelhouse, http, instance_id, reviewer
    )
    original_provider_id = pub.install.provider_id
    cx.refresh()

    with cx.tx(because="Bind baseline Line.", accept="never") as bind_tx:
        bind_tx.stage(
            _build_base_pipe(),
            line_name="sec.baseline_line",
            provider=pub,
            mandate="settle",
            allow_create=True,
        )
    assert bind_tx.receipt is not None and bind_tx.receipt.proposal_id is not None, bind_tx.receipt
    _approve_and_activate(http, instance_id, reviewer, bind_tx.receipt.proposal_id)
    cx.refresh()

    # Routine Input 1: observed_major=3 against baseline min_major=3 -> not_affected.
    run1 = cx.line("sec.baseline_line").run()
    assert run1.status == "succeeded", run1.outcome
    assert run1.gate_outcome is not None and run1.gate_outcome.status == "settled"
    assert _advisory_status_by_slug(cx)["ADV-OSSL-1"] == "not_affected"

    # Data-only reviewed baseline update: raise openssl min_major 3 -> 4 (NO rebuild/re-approval!).
    (openssl_row,) = cx.query("sec.baseline").rows
    rev = cx.set(
        f"sec.baseline/{openssl_row['subject_id']}",
        "min_major",
        4,
        because="Reviewed policy update: openssl min_major raised to 4.",
        accept="never",
    )
    assert rev.proposal is not None
    _approve_and_activate(http, instance_id, reviewer, rev.proposal.proposal_id)

    # Routine Input 2: previously unseen advisory with observed_major=3 -> now affected!
    feed_file.write_text(
        json.dumps(
            {"items": [{"slug": "ADV-OSSL-2", "component": "openssl", "observed_major": 3}]}
        ),
        encoding="utf-8",
    )
    run2 = cx.line("sec.baseline_line").run()
    assert run2.status == "succeeded", run2.outcome
    assert run2.gate_outcome is not None and run2.gate_outcome.status == "settled"
    statuses = _advisory_status_by_slug(cx)
    assert statuses["ADV-OSSL-1"] == "not_affected"
    assert statuses["ADV-OSSL-2"] == "affected"

    # Confirm original provider build was reused untouched.
    catalog = client.list_provider_packages(instance_id)
    matching = [p for p in catalog.installed if p.provider == original_provider_id]
    assert len(matching) == 1

    # Retiring the governed workspace Source fails closed on subsequent runs.
    _retire_source(cx, http, instance_id, reviewer, source_id="ws-current-feed")
    after_retire = cx.line("sec.baseline_line").run()
    assert after_retire.status == "admission_refused"
    assert after_retire.outcome.terminal is not None
    assert after_retire.outcome.terminal.code == "trigger_capture_unavailable"
