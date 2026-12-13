from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from cruxible_client import Cruxible
from cruxible_client import __version__ as CLIENT_VERSION
from cruxible_client import contracts as api
from cruxible_client.authoring.blocks import (
    ProjectionIndependentEvidenceForbidden,
    assert_independent_projection_evidence,
    render_projection_opening,
)
from cruxible_client.authoring.sdk import SDK_CONTRACT_SNAPSHOT_DIGEST, ClaimView
from cruxible_client.authoring.sdk_types import IncompatibleDaemonVersion
from cruxible_client.contracts.artifacts import (
    ArtifactIdentity,
)
from cruxible_client.contracts.declared_blocks import (
    ProjectionBlockStampV1,
    ProjectionClaimBacking,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.semantic import SemanticAddress
from cruxible_core import __version__ as DAEMON_VERSION
from tests.support.claim_types import claim_type as build_claim_type
from tests.support.preflight_results import stub_preflight_result
from tests.support.procedures import named, procedure_definition
from tests.test_client._read_fakes import ClaimTypeRead

_DIGEST = "sha256:" + "1" * 64
_COORDINATE = api.AcceptedCoordinate(
    git_oid="a" * 40,
    semantic_root=_DIGEST,
    generation_root="sha256:" + "2" * 64,
    compiler_digest="sha256:" + "3" * 64,
)


class _Client:
    def __init__(self) -> None:
        self.compiled: dict[str, Any] | None = None
        self.curation_observation: object | None = None
        self.coverage_observations: object | None = None
        self.curation_actions: list[tuple[str, dict[str, object]]] = []
        self.audit_request: dict[str, object] | None = None
        self.claim_type_value_types: dict[str, str] = {
            "sec.vuln.affects_package": "subject<sec.package>"
        }
        self.claim_type_reads = 0

    def head(self, instance_id: str, *, at: object = None) -> api.Head:
        return api.Head(
            instance=instance_id,
            coordinate=_COORDINATE.model_dump(mode="json"),  # type: ignore[arg-type]
            generation=4,
        )

    def get(self, instance_id: str, *, request: Any) -> Any:
        """``get(detail="proof")`` over this fake's ClaimType and Claim views."""

        from cruxible_client.contracts.get_reads import (
            GetCoordinate,
            GetResult,
        )

        assert request.detail == "proof"
        if request.ref.startswith("ClaimType:"):
            kind = "claim_type"
            view: Any = self._claim_type_view(
                instance_id, request.ref.removeprefix("ClaimType:"), at=request.at
            )
        else:
            kind = "claim"
            view = self._claim_view(instance_id, request.ref, at=request.at)
        return GetResult(
            ref=request.ref,
            kind=kind,  # type: ignore[arg-type]
            detail="proof",
            proof=view.model_dump(mode="json"),
            coordinate=GetCoordinate(git_oid=view.coordinate.git_oid[:12], generation=4),
            accepted_coordinate=view.coordinate,
            evaluation_time=request.evaluation_time or datetime(2026, 9, 1, tzinfo=UTC),
        )

    def _claim_view(self, _instance_id: str, _identity: str, **_values: Any) -> Any:
        raise AssertionError("this fake reads no Claim")

    def _claim_type_view(
        self,
        _instance_id: str,
        predicate: str,
        *,
        at: api.AcceptedCoordinate,
    ) -> ClaimTypeRead:
        self.claim_type_reads += 1
        return ClaimTypeRead(
            coordinate=at,
            path=f"claim-types/{predicate}.json",
            predicate=predicate,
            identity=f"ClaimType:{predicate}",
            artifact_digest=_DIGEST,
            envelope={
                **build_claim_type(predicate=predicate).model_dump(mode="json"),
                "value": self.claim_type_value_types.get(predicate, "string{max_len: 256}"),
            },
        )

    def whoami(self, _instance_id: str) -> object:
        from types import SimpleNamespace

        return SimpleNamespace(coordinate=_COORDINATE)

    def since(self, _instance_id: str, **values: object) -> api.SinceResult:
        result_values: dict[str, object] = {
            "coordinate": _COORDINATE.model_dump(mode="json"),
            "generation": 4,
            "rows": [],
            "next_cursor": None,
            "truncated": False,
        }
        return api.SinceResult.model_validate(
            {
                **result_values,
                "result_digest": api._since_digest(  # type: ignore[attr-defined]
                    "playbill-since-result-v1", result_values
                ),
            }
        )

    def resolve_coverage(self, _instance_id: str, **values: object) -> api.CoverageResult:
        self.coverage_observations = values["observations"]
        return api.CoverageResult(
            coordinate=_COORDINATE,
            result={
                "at": _COORDINATE.model_dump(mode="json"),
                "access_profile": {
                    "tag": "playbill-coverage-access-profile-v1",
                    "profile_id": "sdk-default",
                    "permitted_access_classes": ["instance", "public"],
                    "disclose_restricted_existence": True,
                },
                "spans": [],
            },
        )

    def list_curation(self, _instance_id: str, **values: object) -> api.CurationListResult:
        self.curation_list_request = values
        return api.CurationListResult(
            coordinate=_COORDINATE,
            generation=4,
            operational_head_digest="sha256:" + "6" * 64,
            detection=api.CurationDetection(state="never_run", trigger="live"),
            detector_coverage=[],
            result_digest="sha256:" + "7" * 64,
        )

    def audit(self, _instance_id: str, **values: object) -> api.AuditResult:
        self.audit_request = values
        return api.AuditResult(
            coordinate=_COORDINATE,
            generation=4,
            evaluation_time=str(values["evaluation_time"]),
            operational_input_head_digest="sha256:" + "6" * 64,
            audited_through_generation=4,
            rows=[],
            coverage=api.AuditCoverage(
                access_permitted=True,
                declared_scope=api.AuditScope(
                    claim_type_identities=list(values["claim_type_identities"]),
                    subject_kinds=list(values["subject_kinds"]),
                ),
                covered_claims=[],
                candidate_claim_count=0,
                returned_claim_count=0,
                omitted_claim_count=0,
                omission_reasons=[],
            ),
            result_digest="sha256:" + "7" * 64,
        )

    def _curation_action(
        self, operation: str, values: dict[str, object]
    ) -> api.CurationActionResult:
        self.curation_actions.append((operation, values))
        return api.CurationActionResult(
            coordinate=_COORDINATE,
            generation=4,
            operational_head_digest="sha256:" + "6" * 64,
            item={"item_id": values["item_id"], "status": "resolved"},
        )

    def overrule_curation(self, _instance_id: str, **values: object) -> api.CurationActionResult:
        return self._curation_action("overrule", values)

    def accept_fixed_curation(
        self, _instance_id: str, **values: object
    ) -> api.CurationActionResult:
        return self._curation_action("accept_fixed", values)

    def suppress_curation(self, _instance_id: str, **values: object) -> api.CurationActionResult:
        return self._curation_action("suppress", values)

    def compile_authoring(
        self, _instance_id: str, **values: object
    ) -> api.AuthoringPreflightResult:
        self.compiled = dict(values)
        return stub_preflight_result(intent_id="AIT-" + "1" * 32)

    def get_authoring_intent(
        self, _instance_id: str, _intent_id: str
    ) -> api.AuthoringIntentViewRecord:
        assert self.compiled is not None
        return api.AuthoringIntentViewRecord(
            intent={
                "intent_id": "AIT-" + "1" * 32,
                "intent_revision": 1,
                "payload": self.compiled["payload"],
            }
        )

    def close(self) -> None:
        return None


def _workspace(path: Path) -> None:
    (path / ".cruxible").mkdir()
    (path / ".cruxible" / "files.yaml").write_text(
        """\
tag: playbill-source-catalog-v1
catalog_kind: portable
entries:
  - name: corpus.runbook
    locator: corpus/runbook.md
    document_id: runbook
    document_kind: runbook
    title: Runbook
    media_type: text/markdown
    compiler_profile: document-v1
    required_tier: governed_write
    governance_scope: [Document:runbook]
""",
        encoding="utf-8",
    )
    (path / "corpus").mkdir()
    (path / "corpus" / "runbook.md").write_text(
        "Patch KEV systems within 48 hours.\n", encoding="utf-8"
    )


def test_sdk_since_uses_its_active_orientation(tmp_path: Path) -> None:
    _workspace(tmp_path)
    pb = Cruxible._from_client(  # type: ignore[arg-type]
        _Client(),
        instance_id="inst_test",
        workspace=tmp_path,
        clock=lambda: datetime(2026, 8, 24, 12, tzinfo=UTC),
    )

    result = pb.since(2)

    assert result.generation == 4
    assert result.rows == []


def test_sdk_audit_uses_current_head_and_explicit_time(tmp_path: Path) -> None:
    _workspace(tmp_path)
    client = _Client()
    pb = Cruxible._from_client(  # type: ignore[arg-type]
        client,
        instance_id="inst_test",
        workspace=tmp_path,
        clock=lambda: datetime(2026, 8, 24, 12, tzinfo=UTC),
    )

    result = pb.audit(
        claim_type_identities=("ClaimType:status",),
        subject_kinds=("work_item",),
        max_rows=9,
        max_bytes=4096,
    )

    assert result.audited_through_generation == 4
    assert client.audit_request is not None
    assert client.audit_request["at"] is None
    assert client.audit_request["claim_type_identities"] == ("ClaimType:status",)
    assert client.audit_request["subject_kinds"] == ("work_item",)


def test_sdk_declared_block_refuses_every_citation_role_inside_it(
    tmp_path: Path,
) -> None:
    """A copy of projection bytes attests them into concrete as evidence would.

    `copied_from` used to walk past the guard by its role alone. The daemon now
    refuses every role at lowering and at the citation gate; the SDK guard is
    the fast path, and a selection of prose OUTSIDE the block hands the daemon
    the page so it can prove the span independent itself.
    """

    _workspace(tmp_path)
    source = tmp_path / "corpus" / "runbook.md"
    body = b"Patch KEV systems within 48 hours.\n"
    stamp = ProjectionBlockStampV1(
        source_id="corpus.runbook",
        block_id="policy",
        declared_generation=1,
        declared_coordinate=AcceptedCoordinate.model_validate(_COORDINATE.model_dump(mode="json")),
        backing=(
            ProjectionClaimBacking(
                identity=ArtifactIdentity(kind="Claim", name="CLM-source"),
                statement_digest="sha256:" + "9" * 64,
            ),
        ),
        body_digest="sha256:" + hashlib.sha256(body).hexdigest(),
    )
    page = (
        b"Preamble the author wrote.\n"
        b"A second preamble line.\n"
        + render_projection_opening(stamp)
        + body
        + b"<!-- /cruxible:block:policy -->\n"
    )
    source.write_bytes(page)
    pb = Cruxible._from_client(  # type: ignore[arg-type]
        _Client(),
        instance_id="inst_test",
        workspace=tmp_path,
        clock=lambda: datetime(2026, 8, 24, 12, tzinfo=UTC),
    )
    selector = pb.file("corpus/runbook.md")
    selection = selector.anchor("within 48 hours")
    outside = selector.anchor("Preamble the author wrote")

    with pytest.raises(ProjectionIndependentEvidenceForbidden) as evidence_refusal:
        assert_independent_projection_evidence(
            source_id=selection.source_id,
            content=selection.content,
            start_byte=selection.start_byte,
            end_byte=selection.end_byte,
        )
    assert evidence_refusal.value.code == "cruxible.projection.evidence_from_projection"
    # Selection of prose outside the declared projection block passes cleanly.
    assert_independent_projection_evidence(
        source_id=outside.source_id,
        content=outside.content,
        start_byte=outside.start_byte,
        end_byte=outside.end_byte,
    )
    assert outside.content == page


def test_sdk_procedure_run_binds_its_typed_input_contract_coordinate(tmp_path: Path) -> None:
    _workspace(tmp_path)

    from cruxible_client.contracts.procedures.artifacts import procedure_artifact_digest
    from cruxible_client.contracts.procedures.models import ProjectNode
    from tests.test_procedures.test_procedure_execution import (
        _hard_caps,
        _owned_accepted,
        _owned_contract,
        _owned_pin,
    )

    # Namespaced: the fixture Contract registry is process-wide and first
    # declaration wins, so a bare "input"/"output" would rebind every later
    # fixture that pins those shared names (and change its run identity).
    ci = _owned_contract("daily-summary.input", {"account": "string"})
    co = _owned_contract("daily-summary.output", {"ok": "bool"})
    cp = _owned_contract("daily-summary.params", {"a": "int", "b": "int"})
    pp = _owned_pin("contract-params", cp)
    pi, po = _owned_pin("contract-in", ci), _owned_pin("contract-out", co)
    artifact = _owned_accepted(
        procedure_definition(
            name="daily-summary",
            contract_in=named(pi),
            contract_out=named(po),
            parameter_contract=named(pp),
            parameter_defaults={"a": 1},
            nodes=(ProjectNode(node_id="result", fields={"ok": True}, as_="result"),),
            hard_caps=_hard_caps(),
        ),
        contracts=(ci, co, cp),
        pins=(pi, po, pp),
    ).procedure

    class ProcedureClient(_Client):
        def procedure_readiness(self, *args, **kwargs):
            return api.ProcedureReadiness.model_construct(
                coordinate=_COORDINATE,
                artifact=artifact,
                artifact_digest=procedure_artifact_digest(artifact).tagged,
                # The readiness read carries the governed boundary Contracts.
                contracts=[ci, co, cp],
            )

        def __init__(self) -> None:
            super().__init__()
            self.runs: list[dict[str, object]] = []

        def run_procedure(
            self,
            _instance_id: str,
            name: str,
            **values: object,
        ) -> api.ProcedureRunState:
            self.runs.append(values)
            lane = "replay" if values["at"] is not None else "current"
            return api.ProcedureRunState(
                run_id="RUN-" + "a" * 64,
                procedure_identity={"kind": "Procedure", "name": name},
                procedure_artifact_digest=_DIGEST,
                bound_coordinate=_COORDINATE,
                head_at_admission=_COORDINATE,
                lane=lane,
                evaluation_time=str(values["evaluation_time"]),
                status="succeeded",
                pending_inputs=[],
                outcomes=[],
                next_operation={"kind": "done"},
                result={"ok": True},
            )

    client = ProcedureClient()
    pb = Cruxible._from_client(  # type: ignore[arg-type]
        client,
        instance_id="inst_test",
        workspace=tmp_path,
        clock=lambda: datetime(2026, 8, 24, 12, tzinfo=UTC),
    )
    procedure = pb.accepted_procedure("daily-summary")

    assert (
        procedure.run(input=procedure.input(account="one"), parameters=procedure.params(b=2)).status
        == "succeeded"
    )
    assert (
        procedure.run(
            at=pb.coordinate, input=procedure.input(account="one"), parameters=procedure.params(b=2)
        ).status
        == "succeeded"
    )
    assert client.runs[0]["at"] == _COORDINATE
    assert client.runs[0]["input"] == {"account": "one"}
    assert client.runs[1]["at"] == _COORDINATE
    run = procedure.run(input=procedure.input(account="one"), parameters=procedure.params(b=2))
    assert run.succeeded and run.result.ok is True
    assert run.outcome.status == "succeeded"
    with pytest.raises(TypeError, match="record"):
        procedure.run(input={"account": "one"})
    run._raw = run._raw.model_copy(update={"status": "halted", "result": None})
    assert not run.succeeded
    with pytest.raises(ValueError, match="no successful output"):
        _ = run.result

    overrides = procedure.params(b=2)
    assert overrides.model_dump(mode="json") == {"b": 2}
    assert procedure.run(input=procedure.input(account="one"), parameters=overrides).succeeded
    assert client.runs[-1]["parameters"] == {"b": 2}
    assert procedure.definition.definition.parameter_defaults == {"a": 1}
    with pytest.raises(ValueError, match="b"):
        procedure.params()
    with pytest.raises(ValueError, match="a"):
        procedure.params(a="one", b=2)
    with pytest.raises(ValueError, match="a"):
        procedure.params(a=None, b=2)


def test_sdk_line_run_carries_the_asserted_identity_occurrence_and_event(tmp_path: Path) -> None:
    _workspace(tmp_path)

    class LineClient(_Client):
        def __init__(self) -> None:
            super().__init__()
            self.line_request: dict[str, object] = {}

        def run_line(
            self,
            _instance_id: str,
            line: str,
            **values: object,
        ) -> api.ProcedureRunState:
            self.line_request = {"line": line, **values}
            return api.ProcedureRunState(
                run_id="RUN-" + "b" * 64,
                procedure_identity={"kind": "Procedure", "name": "daily-summary"},
                procedure_artifact_digest=_DIGEST,
                bound_coordinate=_COORDINATE,
                head_at_admission=_COORDINATE,
                lane="current",
                evaluation_time=str(values["evaluation_time"]),
                status="succeeded",
                pending_inputs=[],
                outcomes=[],
                next_operation={"kind": "done"},
                result={"ok": True},
            )

    client = LineClient()
    pb = Cruxible._from_client(  # type: ignore[arg-type]
        client,
        instance_id="inst_test",
        workspace=tmp_path,
        clock=lambda: datetime(2026, 8, 24, 12, tzinfo=UTC),
    )

    line = pb.line("daily-line")
    assert line.run(occurrence_id="sha256:" + "c" * 64).status == "succeeded"
    assert client.line_request == {
        "resolution_contract": None,
        "parameters": None,
        "event": None,
        "repeat": False,
        "line": "daily-line",
        "occurrence_id": "sha256:" + "c" * 64,
        "evaluation_time": "2026-08-24T12:00:00+00:00",
    }

    contract = api.ResolutionContractReference(
        identity={"kind": "ResolutionContract", "name": "test"},
        artifact_digest=_DIGEST,
        coordinate=_COORDINATE.model_dump(),
    )
    event = api.TriggerEventReference(
        run_id="RUN-anchor",
        partition_id="direct:anchor",
        sequence=1,
        record_digest=_DIGEST,
    )
    line.run(resolution_contract=contract, event=event, repeat=True)
    assert client.line_request["resolution_contract"] == contract
    assert client.line_request["event"] == event
    assert client.line_request["repeat"] is True


def test_procedure_run_track_record_reads_the_procedure_card_from_get(tmp_path: Path) -> None:
    """The track record comes from `get` on the run's Procedure, not a search row.

    Search rows never carried ``track_record``, so the old read always answered
    None. The Procedure card does, one entry per accepted promotion.
    """

    _workspace(tmp_path)
    from cruxible_client.contracts.get_reads import (
        GetCoordinate,
        GetProcedureCard,
        GetProcedureTrackRecord,
        GetResult,
    )

    entry = GetProcedureTrackRecord(
        promotion="daily-summary-runs",
        first_sequence=1,
        last_sequence=4,
        output={"succeeded": 3, "halted": 1},
        output_digest="sha256:" + "6" * 64,
        promotion_digest="sha256:" + "7" * 64,
    )

    class TrackRecordClient(_Client):
        def __init__(self) -> None:
            super().__init__()
            self.gets: list[Any] = []

        def get(self, _instance_id: str, *, request: Any) -> GetResult:
            self.gets.append(request)
            return GetResult(
                ref=request.ref,
                kind="procedure",
                detail=request.detail,
                card=GetProcedureCard(
                    procedure="daily-summary",
                    inputs={"input": "daily-summary-input"},
                    runnable="direct",
                    track_record=(entry,),
                ),
                coordinate=GetCoordinate(git_oid="a" * 12, generation=3),
                accepted_coordinate=_COORDINATE,
                evaluation_time=datetime(2026, 8, 24, 12, tzinfo=UTC),
            )

    client = TrackRecordClient()
    pb = Cruxible._from_client(  # type: ignore[arg-type]
        client,
        instance_id="inst_test",
        workspace=tmp_path,
        clock=lambda: datetime(2026, 8, 24, 12, tzinfo=UTC),
    )
    from cruxible_client.authoring.sdk import ProcedureRun

    run = ProcedureRun(
        pb,
        api.ProcedureRunState(
            run_id="RUN-" + "a" * 64,
            procedure_identity={"kind": "Procedure", "name": "daily-summary"},
            procedure_artifact_digest=_DIGEST,
            bound_coordinate=_COORDINATE,
            head_at_admission=_COORDINATE,
            lane="current",
            evaluation_time="2026-08-24T12:00:00+00:00",
            status="succeeded",
            pending_inputs=[],
            outcomes=[],
            next_operation={"kind": "done"},
            result={"ok": True},
        ),
    )

    assert run.track_record == (entry,)
    (request,) = client.gets
    assert request.ref == "Procedure:daily-summary"
    assert request.detail == "summary"


def test_claim_view_mints_capture_refs_from_typed_admission_accounts(tmp_path: Path) -> None:
    _workspace(tmp_path)

    class ClaimClient(_Client):
        def _claim_view(
            self,
            _instance_id: str,
            _identity: str,
            **_values: Any,
        ) -> api.ClaimViewRecord:
            return api.ClaimViewRecord(
                tag="playbill-claim-read-v2",
                coordinate_kind="canonical",
                coordinate=_COORDINATE,
                envelope={"identity": "Claim:CLM-typed", "revision": 2},
                facts=[
                    {
                        "schema_id": "cruxible.claim.statement",
                        "value": {
                            "subject": {"artifact_path": "subjects/secops.policy/a.json"},
                            "predicate": "secops.policy.patch_sla",
                            "qualifier": None,
                            "role": "normative",
                            "object": {"kind": "literal", "value": 48},
                        },
                    },
                    {
                        "schema_id": "cruxible.claim.lifecycle",
                        "value": {"lifecycle": {"state": "live"}},
                    },
                    {
                        "schema_id": "cruxible.claim.current_verdict",
                        "value": {"verdict": "supported"},
                    },
                ],
                admission_evaluation_time="2026-08-28T12:00:00Z",
                statement=api.ClaimStatementCard(
                    subject={
                        "artifact_path": "subjects/secops.policy/a.json",
                        "selector": {"scheme": "artifact-v1", "value": ""},
                    },
                    predicate="secops.policy.patch_sla",
                    object={"kind": "literal", "value": 48},
                    role="normative",
                    qualifier=None,
                    lifecycle="live",
                ),
                admission_accounts=[
                    api.CaptureAdmissionAccount(
                        tag="cruxible-capture-admission-account-v2",
                        citation_id="sha256:" + "6" * 64,
                        capture_digest="sha256:" + "7" * 64,
                        citation_role="evidence",
                        citation_origin="independent",
                        capture_contract_identity="CaptureContract:repo.work-items",
                        capture_contract_digest="sha256:" + "8" * 64,
                        status="admitted",
                        decision=api.CaptureEvidenceAdmission(
                            tag="cruxible-capture-evidence-admission-v2", status="admitted"
                        ),
                    )
                ],
            )

    pb = Cruxible._from_client(  # type: ignore[arg-type]
        ClaimClient(),
        instance_id="inst_test",
        workspace=tmp_path,
    )

    view = pb.get("Claim:CLM-typed").value
    assert isinstance(view, ClaimView)
    (capture,) = view.captures

    assert capture.capture_digest == "sha256:" + "7" * 64
    assert capture.contract_address == "capture-contracts/repo.work-items.json"
    assert capture.citation_role == "evidence"


def test_connect_accepts_current_daemon_package_with_current_served_snapshot(
    monkeypatch,
    tmp_path: Path,
) -> None:  # type: ignore[no-untyped-def]
    _workspace(tmp_path)
    calls: list[str] = []

    class _CurrentClient(_Client):
        def __init__(self, **_values: object) -> None:
            super().__init__()
            calls.append("connect")

        def _version_info(self) -> tuple[str, str]:
            calls.append("version_info")
            return DAEMON_VERSION, SDK_CONTRACT_SNAPSHOT_DIGEST

        def close(self) -> None:
            calls.append("close")

    monkeypatch.setattr("cruxible_client.authoring.sdk.CruxibleClient", _CurrentClient)

    assert CLIENT_VERSION == DAEMON_VERSION
    playbill = Cruxible.connect(
        target="http://explicit",
        instance="inst_test",
        workspace=tmp_path,
    )
    try:
        assert playbill.coordinate.git_oid == _COORDINATE.git_oid
        assert playbill.coordinate.generation_root == _COORDINATE.generation_root
        assert calls == ["connect", "version_info"]
    finally:
        playbill.close()
    assert calls == ["connect", "version_info", "close"]


def test_connect_refuses_mismatched_served_snapshot_before_instance_io(
    monkeypatch,
    tmp_path: Path,
) -> None:  # type: ignore[no-untyped-def]
    context = tmp_path / "context.json"
    context.write_text(
        '{"server_url":"http://remembered","server_socket":"/'
        'tmp/remembered.sock",'
        '"instance_id":"inst_test"}\n',
        encoding="utf-8",
    )
    calls: list[str] = []
    connection: dict[str, object] = {}

    daemon_snapshot_digest = "sha256:" + "9" * 64
    # Another major.minor series: even reads refuse at connect.
    major, minor, *_ = CLIENT_VERSION.split(".")
    other_series = f"{major}.{int(minor) + 1}.0"

    class _MismatchedClient:
        def __init__(self, **values: object) -> None:
            calls.append("connect")
            connection.update(values)

        def _version_info(self) -> tuple[str, str]:
            calls.append("version_info")
            return other_series, daemon_snapshot_digest

        def close(self) -> None:
            calls.append("close")

    monkeypatch.setattr("cruxible_client.authoring.sdk.CruxibleClient", _MismatchedClient)

    try:
        Cruxible.connect(
            context=context,
            target="http://explicit",
            instance="inst_test",
            workspace=tmp_path,
        )
    except IncompatibleDaemonVersion as exc:
        assert exc.client_version == CLIENT_VERSION
        assert exc.daemon_version == other_series
        assert exc.client_snapshot_digest == SDK_CONTRACT_SNAPSHOT_DIGEST
        assert exc.daemon_snapshot_digest == daemon_snapshot_digest
        message = str(exc)
        assert f"client_version={CLIENT_VERSION}" in message
        assert f"daemon_version={other_series}" in message
        assert f"client_snapshot_digest={SDK_CONTRACT_SNAPSHOT_DIGEST}" in message
        assert f"daemon_snapshot_digest={daemon_snapshot_digest}" in message
        assert "upgrade the client or daemon" in message
    else:  # pragma: no cover - the handshake must fail closed
        raise AssertionError("mismatched daemon snapshot was accepted")
    assert calls == ["connect", "version_info", "close"]
    assert connection["base_url"] == "http://explicit"
    assert connection["socket_path"] is None


def test_connect_across_patch_skew_serves_reads_and_refuses_writes_before_sending(
    monkeypatch,
    tmp_path: Path,
) -> None:  # type: ignore[no-untyped-def]
    import httpx

    _workspace(tmp_path)
    major, minor, *_ = CLIENT_VERSION.split(".")
    paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/version":
            return httpx.Response(
                200,
                json={
                    "version": f"{major}.{minor}.999",
                    "sdk_contract_snapshot_digest": "sha256:" + "9" * 64,
                },
            )
        return httpx.Response(404, json={"error_type": "NotFound", "message": "absent"})

    original = httpx.Client

    def client(**kwargs: Any) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(respond)
        return original(**kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    monkeypatch.delenv("CRUXIBLE_SKIP_VERSION_CHECK", raising=False)

    with Cruxible.connect(
        target="http://daemon.invalid", instance="inst_test", workspace=tmp_path, at=_COORDINATE
    ) as cx:
        with pytest.raises(Exception) as read:
            cx.next()
        assert not isinstance(read.value, IncompatibleDaemonVersion)
        assert "/api/v1/inst_test/coverage/resolve" in paths  # a read POST went out

        proposal = "sha256:" + "1" * 64
        with pytest.raises(IncompatibleDaemonVersion, match="Reads still serve"):
            cx.activate(proposal)
        with pytest.raises(IncompatibleDaemonVersion):
            cx.proposal(proposal).reject(reason="no")
        assert not [path for path in paths if path.endswith(("/activate", "/reject"))]
        assert paths.count("/version") == 1


def test_sdk_measure_and_readings_carry_the_run_and_observation_basis(tmp_path: Path) -> None:
    _workspace(tmp_path)
    observation = datetime(2026, 8, 24, 12, tzinfo=UTC)
    coordinate = AcceptedCoordinate.model_validate(_COORDINATE.model_dump(mode="json"))

    class MeasureClient(_Client):
        def __init__(self) -> None:
            super().__init__()
            self.measure_requests: list[api.ProcedureMeasureRequest] = []
            self.readings_requests: list[api.ProcedureReadingsRequest] = []

        def measure_procedure(
            self,
            _instance_id: str,
            name: str,
            *,
            request: api.ProcedureMeasureRequest,
        ) -> api.ProcedureMeasureResult:
            self.measure_requests.append(request)
            return api.ProcedureMeasureResult(
                procedure_identity={"kind": "Procedure", "name": name},
                procedure_artifact_digest=_DIGEST,
                activation_coordinate=coordinate,
                observation_coordinate=coordinate,
                observation_time=observation,
                run_id=request.run_id,
                rows=(
                    api.ProcedureMeasurementRow(
                        measurement_name="rows-present",
                        measurement_kind="accepted_query",
                        contract_id="RSC-" + "a" * 32,
                        activation_id="RSA-" + "a" * 32,
                        subject_grain="procedure_unit",
                        subject=SemanticAddress.procedure_unit("procedures/daily-summary.json"),
                        status="pending",
                        eligibility=api.ProcedureMeasurementEligibility(
                            activation_coordinate=coordinate,
                            activated_at=observation,
                            check_at=observation,
                            expires_at=observation.replace(hour=13),
                            observation_coordinate=coordinate,
                            observation_time=observation,
                            window="before_check",
                        ),
                        reading_status="no_resolution",
                        detail="the measurement window has not opened",
                    ),
                ),
            )

        def list_procedure_readings(
            self,
            _instance_id: str,
            name: str,
            *,
            request: api.ProcedureReadingsRequest,
        ) -> api.ProcedureReadingsResult:
            self.readings_requests.append(request)
            return api.ProcedureReadingsResult(
                procedure_identity={"kind": "Procedure", "name": name},
                procedure_artifact_digest=_DIGEST,
                activation_coordinate=coordinate,
                observation_coordinate=coordinate,
                observation_time=observation,
                contracts=(),
                readings=(),
            )

    client = MeasureClient()
    pb = Cruxible._from_client(  # type: ignore[arg-type]
        client,
        instance_id="inst_test",
        workspace=tmp_path,
        clock=lambda: observation,
    )
    procedure = pb.accepted_procedure("daily-summary")

    batch = procedure.measure(run="RUN-" + "a" * 64, measurements=("rows-present",))
    assert batch.run_id == "RUN-" + "a" * 64
    assert batch["rows-present"].status == "pending"
    assert batch["rows-present"].reading_status == "no_resolution"
    with pytest.raises(KeyError):
        batch["absent"]
    sent = client.measure_requests[0]
    assert sent.run_id == "RUN-" + "a" * 64
    assert sent.measurement_names == ("rows-present",)
    assert sent.evaluation_time == observation

    page = procedure.readings(measurements=("rows-present",), limit=10)
    assert page.readings == ()
    listed = client.readings_requests[0]
    assert listed.limit == 10 and listed.measurement_names == ("rows-present",)
    assert listed.evaluation_time == observation
