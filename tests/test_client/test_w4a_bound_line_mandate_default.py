"""Regression suite for W4A sdk-bound-line-mandate-default.

Verifies:
1. Omitted ``mandate=`` on any new bound Line (both ordinary/observation and
   ``role="normative"`` outputs) always defaults to ``"propose"`` — never silently
   granting automatic settlement — and running the Line opens a pending proposal
   while accepted state remains unchanged.
2. Explicit ``mandate="propose"`` matches omitted ``mandate=`` identically, and
   passing ``scope=`` without explicit ``mandate="settle"`` refuses eagerly.
3. Explicit ``mandate="settle"`` constructs the exact scoped settle Mandate
   (preserving explicit scope, namespaces, subject_creation, and expiry) and
   allows automatic settlement when run.
4. Revising an existing bound Line and renewing an accepted Mandate via
   ``renew_mandate=True`` or ``tx.renew_mandate(...)`` preserves existing grant
   and governance semantics cleanly.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Field, Subject
from cruxible_client.advanced import PipelineError
from cruxible_client.authoring.pipeline import compile_pipeline_definitions
from cruxible_client.contracts.authoring.inputs import (
    CaptureContractInput,
    LineInput,
    ProcedureMandateInput,
)
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.operational_reads import GetLineCard, GetMandateCard
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.runtime import host_api
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from tests.test_server.conftest import _fresh_playbill_http, playbill_http  # noqa: F401
from tests.test_server.test_provider_installation import installer_http  # noqa: F401
from tests.test_server.test_provider_publish import publisher  # noqa: F401


class ObsFinding(Subject):
    kind: ClassVar[str] = "w4a.obs_finding"
    status: Annotated[
        Literal["open", "closed"],
        Field(role="observation", permitted_roles=("observation",), evidence="self"),
    ] = "open"


class ReleaseGate(Subject):
    kind: ClassVar[str] = "w4a.release_gate"
    status: Annotated[
        Literal["ship", "block_release", "hold_for_review"],
        Field(role="normative", permitted_roles=("normative", "observation")),
    ] = "hold_for_review"


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 12, 13, 12, 0, tzinfo=UTC),
    )


def test_omitted_mandate_defaults_to_propose_for_observation_and_normative_outputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """compile_pipeline_definitions defaults omitted mandate= to propose on all new bound Lines."""
    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer_key = next(gen)
    try:
        cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
        with cx.tx(because="Seed vocabulary and feed capture contract") as seed:
            seed.add_definitions(
                CaptureContractInput(
                    kind="capture_contract",
                    capture_contract=CaptureContractInputRecord(
                        name="w4a.feed",
                        shape="http_response",
                        grade="observed",
                    ),
                )
            )
            seed.schema(ObsFinding, ReleaseGate)

        feed_in = cx.file_input(
            "feed",
            capture_contract="w4a.feed",
            logical_source="w4a.feed",
            path="feed.json",
        )
        obs_pipe = cx.pipeline(
            "w4a.obs_pipe",
            inputs=[feed_in],
            outputs=ObsFinding.emit(cx, role="observation"),
        )
        norm_pipe = cx.pipeline(
            "w4a.norm_pipe",
            inputs=[feed_in],
            outputs=ReleaseGate.emit(cx, role="normative"),
        )

        # 1. Both observation and normative pipelines default to propose when mandate= is omitted.
        for pipe, expected_kind in (
            (obs_pipe, "w4a.obs_finding"),
            (norm_pipe, "w4a.release_gate"),
        ):
            _name_default, defs_default = compile_pipeline_definitions(
                cx,
                pipe,
                provider="reducer_prov/1.0.0",
                operation="reduce",
                expires="P14D",
            )
            line_default = next(d for d in defs_default if isinstance(d, LineInput))
            mandate_default = next(d for d in defs_default if isinstance(d, ProcedureMandateInput))
            assert line_default.max_authority == "propose"
            assert mandate_default.grants == "propose"
            assert mandate_default.scope == ()
            assert mandate_default.namespace == ("claims", f"subjects/{expected_kind}")
            assert mandate_default.expires == "P14D"

            # Explicit mandate="propose" produces the exact same Line and Mandate inputs.
            _name_explicit, defs_explicit = compile_pipeline_definitions(
                cx,
                pipe,
                provider="reducer_prov/1.0.0",
                operation="reduce",
                mandate="propose",
                expires="P14D",
            )
            line_explicit = next(d for d in defs_explicit if isinstance(d, LineInput))
            mandate_explicit = next(
                d for d in defs_explicit if isinstance(d, ProcedureMandateInput)
            )
            assert line_explicit == line_default
            assert mandate_explicit == mandate_default

        # 2. Passing scope= without explicit mandate="settle" refuses eagerly (no silent drop).
        for bad_mandate in (None, "propose"):
            with pytest.raises(PipelineError, match="mandate='settle'"):
                compile_pipeline_definitions(
                    cx,
                    norm_pipe,
                    provider="reducer_prov/1.0.0",
                    operation="reduce",
                    mandate=bad_mandate,
                    scope="from_pipeline",
                )

        # 3. Explicit mandate="settle" preserves exact scoped settle Mandate, expiry & creation.
        explicit_scope = [
            {
                "claim_type": "ClaimType:w4a.release_gate.status",
                "changes": {
                    "create": {"basis": ["derived"]},
                    "revise": {"basis": ["derived"]},
                },
                "binds": "subject",
            }
        ]
        target_expiry = datetime(2028, 7, 1, 0, 0, tzinfo=UTC)
        _name_settle, defs_settle = compile_pipeline_definitions(
            cx,
            norm_pipe,
            provider="reducer_prov/1.0.0",
            operation="reduce",
            mandate="settle",
            scope=explicit_scope,
            allow_create=[ReleaseGate],
            expires_at=target_expiry,
        )
        line_settle = next(d for d in defs_settle if isinstance(d, LineInput))
        mandate_settle = next(d for d in defs_settle if isinstance(d, ProcedureMandateInput))
        assert line_settle.max_authority == "settle"
        assert mandate_settle.grants == "settle"
        assert mandate_settle.namespace == ("claims",)
        assert mandate_settle.subject_creation == ("w4a.release_gate",)
        assert mandate_settle.expires_at == target_expiry
        assert mandate_settle.scope is not None
        assert [s.claim_type for s in mandate_settle.scope] == ["w4a.release_gate.status"]

        # 4. Explicit mandate="none" stages Line with propose ceiling and zero Mandate.
        _name_none, defs_none = compile_pipeline_definitions(
            cx,
            norm_pipe,
            provider="reducer_prov/1.0.0",
            operation="reduce",
            mandate="none",
        )
        line_none = next(d for d in defs_none if isinstance(d, LineInput))
        assert line_none.max_authority == "propose"
        assert not [d for d in defs_none if isinstance(d, ProcedureMandateInput)]
    finally:
        for _ in gen:
            pass


def test_succession_renewal_and_replacement_preserve_grant_governance_and_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Revising an existing bound Line preserves existing grant governance and approval rules."""
    from tests.test_server.test_automation_succession_f53 import (
        _approve_and_activate,
        _bootstrap_independent_instance,
        _seed_automation_world,
    )

    gen, _client, _instance_id, reviewer_key, cx = _bootstrap_independent_instance(
        tmp_path, monkeypatch
    )
    try:
        _seed_automation_world(cx, reviewer_key)

        class SeededAdvisory(Subject):
            kind: ClassVar[str] = "sec.advisory"
            key: ClassVar[tuple[str, ...]] = ("slug",)
            slug: str
            status: Literal["affected", "not_affected"]

        pipe_v2 = cx.pipeline(
            "sec.ingest",
            inputs=[
                cx.file_input(
                    "feed",
                    capture_contract="sec.raw_source",
                    logical_source="feed.v2",
                    path="feeds/v2.json",
                )
            ],
            outputs=SeededAdvisory.emit(cx),
            description="v2 succession checking grant preservation.",
        )

        # 1. Plain carry (omitted mandate, renew_mandate=False) demotes settle -> propose
        #    while keeping Line.max_authority="settle" for later governed tx.renew_mandate.
        _, defs_carry = compile_pipeline_definitions(
            cx,
            pipe_v2,
            bindings={"reduce": "triage_prov/2.0.0#reduce"},
        )
        line_carry = next(d for d in defs_carry if isinstance(d, LineInput))
        m_carry = next(d for d in defs_carry if isinstance(d, ProcedureMandateInput))
        assert line_carry.max_authority == "settle"
        assert m_carry.name == "sec.ingest.mandate"
        assert m_carry.grants == "propose"

        # 1b. Explicit demotion (propose or none) lowers Line.max_authority to propose (M4).
        _, defs_explicit_demote = compile_pipeline_definitions(
            cx,
            pipe_v2,
            bindings={"reduce": "triage_prov/2.0.0#reduce"},
            mandate="propose",
            expires="P30D",
        )
        line_explicit_demote = next(d for d in defs_explicit_demote if isinstance(d, LineInput))
        m_explicit_demote = next(
            d for d in defs_explicit_demote if isinstance(d, ProcedureMandateInput)
        )
        assert line_explicit_demote.max_authority == "propose"
        assert m_explicit_demote.grants == "propose"

        _, defs_retire_mandate = compile_pipeline_definitions(
            cx,
            pipe_v2,
            bindings={"reduce": "triage_prov/2.0.0#reduce"},
            mandate="none",
        )
        line_retire_mandate = next(d for d in defs_retire_mandate if isinstance(d, LineInput))
        m_retire_mandate = next(
            d for d in defs_retire_mandate if isinstance(d, ProcedureMandateInput)
        )
        assert line_retire_mandate.max_authority == "propose"
        assert m_retire_mandate.retire is True

        # 2. Same-identity renew_mandate=True with omitted mandate= preserves existing settle grant.
        _, defs_renew_default = compile_pipeline_definitions(
            cx,
            pipe_v2,
            bindings={"reduce": "triage_prov/2.0.0#reduce"},
            renew_mandate=True,
            expires="P30D",
        )
        line_renew = next(d for d in defs_renew_default if isinstance(d, LineInput))
        m_renew = next(d for d in defs_renew_default if isinstance(d, ProcedureMandateInput))
        assert line_renew.max_authority == "settle"
        assert m_renew.name == "sec.ingest.mandate"
        assert m_renew.grants == "settle"
        assert m_renew.scope is not None
        assert [s.claim_type for s in m_renew.scope] == ["sec.advisory.status"]
        assert m_renew.subject_creation == ("sec.advisory",)
        assert m_renew.expires == "P30D"

        # 3. renew_mandate=True with explicit mandate="propose" demotes Line & Mandate (M4).
        _, defs_demote = compile_pipeline_definitions(
            cx,
            pipe_v2,
            bindings={"reduce": "triage_prov/2.0.0#reduce"},
            renew_mandate=True,
            mandate="propose",
            expires="P30D",
        )
        line_demote = next(d for d in defs_demote if isinstance(d, LineInput))
        m_demote = next(d for d in defs_demote if isinstance(d, ProcedureMandateInput))
        assert line_demote.max_authority == "propose"
        assert m_demote.grants == "propose"

        # 4. Fresh replacement with omitted or explicit propose lowers Line ceiling (M4).
        for rep_mandate in (None, "propose"):
            _, defs_replace_default = compile_pipeline_definitions(
                cx,
                pipe_v2,
                bindings={"reduce": "triage_prov/2.0.0#reduce"},
                replace_mandate="sec.ingest.mandate",
                mandate=rep_mandate,  # type: ignore[arg-type]
                mandate_name="sec.ingest.mandate_v2",
                expires="P30D",
            )
            line_replace_default = next(d for d in defs_replace_default if isinstance(d, LineInput))
            replace_mandates = [
                d for d in defs_replace_default if isinstance(d, ProcedureMandateInput)
            ]
            assert line_replace_default.max_authority == "propose"
            assert [m.name for m in replace_mandates] == [
                "sec.ingest.mandate",
                "sec.ingest.mandate_v2",
            ]
            assert replace_mandates[0].retire is True
            assert replace_mandates[1].grants == "propose"

        # Passing scope= on fresh replacement without explicit mandate="settle" refuses eagerly.
        with pytest.raises(PipelineError, match="mandate='settle'"):
            compile_pipeline_definitions(
                cx,
                pipe_v2,
                bindings={"reduce": "triage_prov/2.0.0#reduce"},
                replace_mandate="sec.ingest.mandate",
                mandate_name="sec.ingest.mandate_v2",
                scope="from_pipeline",
                expires="P30D",
            )

        # 5. Fresh replacement Mandate with explicit mandate="settle" grants scoped settle.
        _, defs_replace_settle = compile_pipeline_definitions(
            cx,
            pipe_v2,
            bindings={"reduce": "triage_prov/2.0.0#reduce"},
            replace_mandate="sec.ingest.mandate",
            mandate="settle",
            mandate_name="sec.ingest.mandate_v2",
            expires="P30D",
        )
        replace_settle = [d for d in defs_replace_settle if isinstance(d, ProcedureMandateInput)]
        assert replace_settle[1].grants == "settle"
        assert replace_settle[1].scope is not None
        assert [s.claim_type for s in replace_settle[1].scope] == ["sec.advisory.status"]

        # 6. Renewing via tx.renew_mandate(...) respects independent approval rules.
        with cx.tx(because="Renew settle mandate under independent approval policy") as renew_tx:
            renew_tx.renew_mandate(
                "sec.ingest.mandate",
                line_name="sec.ingest.line",
                preserve_scope=True,
                expires="P45D",
            )
        assert renew_tx.receipt is not None
        assert renew_tx.receipt.status == "proposed"
        assert renew_tx.receipt.proposal_id is not None
        _approve_and_activate(cx, reviewer_key, renew_tx.receipt.proposal_id)

        card = cx.get("ProcedureMandate:sec.ingest.mandate").value
        assert isinstance(card, GetMandateCard)
        assert card.grants == "settle"
        assert [s.claim_type for s in card.scope] == ["ClaimType:sec.advisory.status"]
    finally:
        for _ in gen:
            pass


def test_bound_line_default_propose_vs_explicit_settle_and_renewal_e2e(
    publisher: tuple[Any, Any, str, Any, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end execution: omitted mandate proposes without settling; explicit settle settles;
    succession & tx.renew_mandate preserve existing grant governance cleanly."""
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

    (workspace / "obs_feed.json").write_text(
        json.dumps({"id": "obs-1", "status": "closed"}),
        encoding="utf-8",
    )
    (workspace / "gate_feed.json").write_text(
        json.dumps({"id": "rel-1", "status": "ship"}),
        encoding="utf-8",
    )
    (workspace / "gate_feed_v2.json").write_text(
        json.dumps({"id": "rel-2", "status": "block_release"}),
        encoding="utf-8",
    )

    obs_reducer = tmp_path / "obs_reducer.py"
    obs_reducer.write_text(
        "import json\n\n"
        "def reduce_obs(feed):\n"
        "    d = json.loads(feed.text)\n"
        "    return [{'id': d['id'], 'status': d['status']}]\n",
        encoding="utf-8",
    )

    gate_reducer = tmp_path / "gate_reducer.py"
    gate_reducer.write_text(
        "import json\n\n"
        "def reduce_gate(feed):\n"
        "    d = json.loads(feed.text)\n"
        "    return [{'id': d['id'], 'status': d['status']}]\n",
        encoding="utf-8",
    )

    cx = Cruxible._from_client(client, instance_id=instance_id, workspace=workspace)  # noqa: SLF001
    with cx.tx(because="Define ObsFinding and ReleaseGate schema") as tx:
        tx.schema(ObsFinding, ReleaseGate)

    # 1. Ordinary/observation pipeline bound WITHOUT mandate= -> defaults to propose!
    obs_pipe = cx.pipeline(
        "w4a.obs_default",
        inputs=cx.file_input(
            "feed",
            path="obs_feed.json",
            capture_contract="w4a.obs_raw",
            logical_source="w4a.obs_src",
        ),
        outputs=ObsFinding.emit(cx, role="observation"),
        fn=lambda feed: [],
    )
    with cx.tx(because="Register observation pipeline") as tx:
        tx.stage(obs_pipe)
    obs_pub = obs_pipe.publish_provider(obs_reducer, fn="reduce_obs", runtime_wheel=runtime)

    with cx.tx(because="Bind observation Line with omitted mandate=") as tx:
        tx.stage(
            obs_pipe,
            provider=obs_pub.install.build,
            line_name="w4a.obs_default",
            expires="P14D",
        )

    obs_line_card = cx.get("Line:w4a.obs_default").value
    assert isinstance(obs_line_card, GetLineCard)
    assert obs_line_card.authority == "propose"
    obs_mandate_card = cx.get("ProcedureMandate:w4a.obs_default.mandate").value
    assert isinstance(obs_mandate_card, GetMandateCard)
    assert obs_mandate_card.grants == "propose"

    obs_head_before = cx.refresh().coordinate
    obs_run = cx.line("w4a.obs_default").run()
    assert obs_run.succeeded
    assert obs_run.gate_outcome is not None
    assert obs_run.gate_outcome.status != "settled"
    assert obs_run.gate_outcome.proposal_id is not None
    # Accepted state stays completely unchanged until the pending proposal is activated.
    assert cx.refresh().coordinate == obs_head_before
    assert cx.list(ObsFinding) == []

    # 2. Normative pipeline bound WITHOUT mandate= -> ALSO defaults to propose!
    gate_pipe = cx.pipeline(
        "w4a.gate_check",
        inputs=cx.file_input(
            "feed",
            path="gate_feed.json",
            capture_contract="w4a.gate_raw",
            logical_source="w4a.gate_src",
        ),
        outputs=ReleaseGate.emit(cx, role="normative"),
        fn=lambda feed: [],
    )
    with cx.tx(because="Register normative release gate pipeline") as tx:
        tx.stage(gate_pipe)
    gate_pub = gate_pipe.publish_provider(gate_reducer, fn="reduce_gate", runtime_wheel=runtime)

    with cx.tx(because="Bind normative Line with omitted mandate=") as tx:
        tx.stage(
            gate_pipe,
            provider=gate_pub.install.build,
            line_name="w4a.gate_propose",
            expires="P14D",
        )

    propose_line = cx.get("Line:w4a.gate_propose").value
    assert isinstance(propose_line, GetLineCard)
    assert propose_line.authority == "propose"
    propose_mandate = cx.get("ProcedureMandate:w4a.gate_propose.mandate").value
    assert isinstance(propose_mandate, GetMandateCard)
    assert propose_mandate.grants == "propose"

    gate_head_before = cx.refresh().coordinate
    propose_run = cx.line("w4a.gate_propose").run()
    assert propose_run.succeeded
    assert propose_run.gate_outcome is not None
    assert propose_run.gate_outcome.status != "settled"
    pending_prop_id = propose_run.gate_outcome.proposal_id
    assert pending_prop_id is not None
    # Accepted state has ZERO ReleaseGate subjects until the pending proposal is activated.
    assert cx.refresh().coordinate == gate_head_before
    assert cx.list(ReleaseGate) == []

    # Activating the pending proposal lands the ReleaseGate Claim cleanly.
    activation = cx.proposal(pending_prop_id).activate()
    assert activation.status == "accepted"
    assert cx.get(ReleaseGate, "rel-1").status == "ship"

    # 3. Explicit mandate="settle" grants scoped automatic settlement with explicit expiry.
    settle_pipe = cx.pipeline(
        "w4a.gate_auto",
        inputs=cx.file_input(
            "feed",
            path="gate_feed.json",
            capture_contract="w4a.gate_raw",
            logical_source="w4a.gate_src",
        ),
        outputs=ReleaseGate.emit(cx, role="normative"),
        fn=lambda feed: [],
    )
    with cx.tx(because="Register explicit-settle pipeline") as tx:
        tx.stage(settle_pipe)
    settle_pub = settle_pipe.publish_provider(gate_reducer, fn="reduce_gate", runtime_wheel=runtime)

    fixed_expiry = "2028-08-01T00:00:00Z"
    with cx.tx(because="Bind Line with explicit mandate='settle'") as tx:
        tx.stage(
            settle_pipe,
            provider=settle_pub.install.build,
            line_name="w4a.gate_auto",
            mandate="settle",
            mandate_name="w4a.gate_auto.m1",
            expires_at=fixed_expiry,
        )

    settle_line = cx.get("Line:w4a.gate_auto").value
    assert isinstance(settle_line, GetLineCard)
    assert settle_line.authority == "settle"
    settle_mandate = cx.get("ProcedureMandate:w4a.gate_auto.m1").value
    assert isinstance(settle_mandate, GetMandateCard)
    assert settle_mandate.grants == "settle"
    assert [s.claim_type for s in settle_mandate.scope] == ["ClaimType:w4a.release_gate.status"]
    assert settle_mandate.expires_at == datetime(2028, 8, 1, 0, 0, tzinfo=UTC)

    # Running with explicit settle updates accepted state directly.
    (workspace / "gate_feed.json").write_text(
        json.dumps({"id": "rel-1", "status": "block_release"}),
        encoding="utf-8",
    )
    settle_run = cx.line("w4a.gate_auto").run()
    assert settle_run.succeeded
    assert settle_run.gate_outcome is not None
    assert settle_run.gate_outcome.status == "settled"
    assert cx.get(ReleaseGate, "rel-1").status == "block_release"

    # 4. Succession without renew_mandate demotes settle -> propose; tx.renew_mandate restores it.
    settle_pipe_v2 = cx.pipeline(
        "w4a.gate_auto",
        inputs=cx.file_input(
            "feed",
            path="gate_feed_v2.json",
            capture_contract="w4a.gate_raw",
            logical_source="w4a.gate_src_v2",
        ),
        outputs=ReleaseGate.emit(cx, role="normative"),
        fn=lambda feed: [],
        description="v2 gate_auto reading gate_feed_v2.json",
    )
    with cx.tx(because="Succeed gate_auto without renew_mandate (demotes settle to propose)") as tx:
        tx.stage(settle_pipe_v2, carry_lines=True)

    demoted_card = cx.get("ProcedureMandate:w4a.gate_auto.m1").value
    assert isinstance(demoted_card, GetMandateCard)
    assert demoted_card.grants == "propose"

    demoted_run = cx.line("w4a.gate_auto").run()
    assert demoted_run.succeeded
    assert demoted_run.gate_outcome is not None
    assert demoted_run.gate_outcome.status != "settled"
    assert demoted_run.gate_outcome.proposal_id is not None
    assert "rel-2" not in {item.id for item in cx.list(ReleaseGate)}

    # Renewing the demoted Mandate via tx.renew_mandate preserves its settle scope & grants settle.
    with cx.tx(because="Renew demoted settle Mandate via tx.renew_mandate") as tx:
        tx.renew_mandate(
            "w4a.gate_auto.m1",
            line_name="w4a.gate_auto",
            preserve_scope=True,
            expires="P30D",
        )

    renewed_card = cx.get("ProcedureMandate:w4a.gate_auto.m1").value
    assert isinstance(renewed_card, GetMandateCard)
    assert renewed_card.grants == "settle"
    assert [s.claim_type for s in renewed_card.scope] == ["ClaimType:w4a.release_gate.status"]

    renewed_run = cx.line("w4a.gate_auto").run()
    assert renewed_run.succeeded
    assert renewed_run.gate_outcome is not None
    assert renewed_run.gate_outcome.status == "settled"
    assert cx.get(ReleaseGate, "rel-2").status == "block_release"

    # 5. Replacing an existing Mandate with omitted mandate= defaults the fresh replacement
    #    Mandate to propose (never silently minting a brand-new settle identity).
    settle_pipe_v3 = cx.pipeline(
        "w4a.gate_auto",
        inputs=cx.file_input(
            "feed",
            path="gate_feed_v2.json",
            capture_contract="w4a.gate_raw",
            logical_source="w4a.gate_src_v3",
        ),
        outputs=ReleaseGate.emit(cx, role="normative"),
        fn=lambda feed: [],
        description="v3 gate_auto checking replacement mandate default",
    )
    with cx.tx(because="Replace m1 with fresh m2 omitting mandate=") as tx:
        tx.stage(
            settle_pipe_v3,
            replace_mandate="w4a.gate_auto.m1",
            mandate_name="w4a.gate_auto.m2",
            expires="P14D",
        )
    m2_card = cx.get("ProcedureMandate:w4a.gate_auto.m2").value
    assert isinstance(m2_card, GetMandateCard)
    assert m2_card.grants == "propose"
    m2_line = cx.get("Line:w4a.gate_auto").value
    assert isinstance(m2_line, GetLineCard)
    assert m2_line.authority == "propose"


def test_invalid_mandate_spellings_and_carried_line_mandate_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1 + M5: reject unrecognized mandate spellings and unsupported carried-Line transitions."""
    from tests.test_server.test_automation_succession_f53 import (
        _approve_and_activate,
        _bootstrap_independent_instance,
        _seed_automation_world,
    )

    gen, _client, _instance_id, reviewer_key, cx = _bootstrap_independent_instance(
        tmp_path, monkeypatch
    )
    try:
        _seed_automation_world(cx, reviewer_key)

        class SeededAdvisory(Subject):
            kind: ClassVar[str] = "sec.advisory"
            key: ClassVar[tuple[str, ...]] = ("slug",)
            slug: str
            status: Literal["affected", "not_affected"]

        feed_in = cx.file_input(
            "feed",
            capture_contract="sec.raw_source",
            logical_source="feed.b1m5",
            path="feeds/b1m5.json",
        )
        fresh_pipe = cx.pipeline(
            "sec.fresh_b1",
            inputs=[feed_in],
            outputs=SeededAdvisory.emit(cx),
            description="Fresh pipeline verifying B1 invalid mandate spelling refusal.",
        )
        carried_pipe = cx.pipeline(
            "sec.ingest",
            inputs=[feed_in],
            outputs=SeededAdvisory.emit(cx),
            description="Carried pipeline verifying B1 and M5 guards.",
        )

        # B1: Invalid mandate spellings must refuse eagerly on new Lines and replacements,
        # never falling into an open settle branch.
        for bad_spelling in ("propose ", " settle", "observe", "AUTO", "", 123):
            with pytest.raises(PipelineError, match="Invalid mandate="):
                compile_pipeline_definitions(
                    cx,
                    fresh_pipe,
                    provider="triage_prov/2.0.0",
                    operation="reduce",
                    mandate=bad_spelling,  # type: ignore[arg-type]
                    expires="P14D",
                )
            with pytest.raises(PipelineError, match="Invalid mandate="):
                compile_pipeline_definitions(
                    cx,
                    carried_pipe,
                    bindings={"reduce": "triage_prov/2.0.0#reduce"},
                    replace_mandate="sec.ingest.mandate",
                    mandate_name="sec.ingest.mandate_bad",
                    mandate=bad_spelling,  # type: ignore[arg-type]
                    expires="P14D",
                )

        # M5a: Carried Line with existing settle Mandate refuses explicit mandate="settle"
        # without renew_mandate=True / replace_mandate=, and refuses bare scope=.
        with pytest.raises(PipelineError, match="renew_mandate=True"):
            compile_pipeline_definitions(
                cx,
                carried_pipe,
                bindings={"reduce": "triage_prov/2.0.0#reduce"},
                mandate="settle",
                expires="P14D",
            )
        with pytest.raises(PipelineError, match="renew_mandate=True"):
            compile_pipeline_definitions(
                cx,
                carried_pipe,
                bindings={"reduce": "triage_prov/2.0.0#reduce"},
                scope="from_pipeline",
            )

        # M5b: Carried Line whose only active Mandate was already retired in the tx refuses
        # scope/mandate options when no fresh mandate_name= is provided (never silently dropped).
        with pytest.raises(PipelineError, match="no active Mandate"):
            compile_pipeline_definitions(
                cx,
                carried_pipe,
                bindings={"reduce": "triage_prov/2.0.0#reduce"},
                scope="from_pipeline",
                prior_retired_mandates=frozenset({"sec.ingest.mandate"}),
            )
        with pytest.raises(PipelineError, match="no active Mandate"):
            compile_pipeline_definitions(
                cx,
                carried_pipe,
                bindings={"reduce": "triage_prov/2.0.0#reduce"},
                mandate="settle",
                prior_retired_mandates=frozenset({"sec.ingest.mandate"}),
            )

        # Demote sec.ingest.mandate to active propose to test M5c on a live propose Mandate.
        with cx.tx(because="Demote sec.ingest.mandate to propose for M5c test") as demote_tx:
            demote_tx.renew_mandate(
                "sec.ingest.mandate",
                line_name="sec.ingest.line",
                grants="propose",
                expires="P14D",
            )
        assert demote_tx.receipt is not None and demote_tx.receipt.proposal_id is not None
        _approve_and_activate(cx, reviewer_key, demote_tx.receipt.proposal_id)
        cx.refresh()

        propose_mandate = cx.get("ProcedureMandate:sec.ingest.mandate").value
        assert isinstance(propose_mandate, GetMandateCard)
        assert propose_mandate.grants == "propose"

        carried_pipe_v3 = cx.pipeline(
            "sec.ingest",
            inputs=[feed_in],
            outputs=SeededAdvisory.emit(cx),
            description="v3 carried pipeline verifying M5c on an existing propose Mandate.",
        )

        # M5c: Existing propose Mandate refuses explicit mandate="settle" (with or without
        # renew_mandate=True and scope=), naming replace_mandate= instead of silently staying
        # propose or emitting a misleading "requires mandate='settle'" error.
        # R2 observation: explicit valid_from on a carried propose Mandate with omitted expires=
        # is preserved (never silently overwritten by the previous valid_from).
        from datetime import datetime, timedelta

        new_valid_from = datetime.now(UTC) + timedelta(days=1)
        _, carried_vf_defs = compile_pipeline_definitions(
            cx,
            carried_pipe_v3,
            bindings={"reduce": "triage_prov/2.0.0#reduce"},
            valid_from=new_valid_from,
        )
        vf_mandates = [m for m in carried_vf_defs if isinstance(m, ProcedureMandateInput)]
        assert len(vf_mandates) == 1
        assert vf_mandates[0].grants == "propose"
        assert vf_mandates[0].valid_from == new_valid_from
        with pytest.raises(PipelineError, match="must be earlier than expires_at"):
            compile_pipeline_definitions(
                cx,
                carried_pipe_v3,
                bindings={"reduce": "triage_prov/2.0.0#reduce"},
                valid_from=datetime.now(UTC) + timedelta(days=365),
            )

        with pytest.raises(PipelineError, match="replace_mandate='sec.ingest.mandate'"):
            compile_pipeline_definitions(
                cx,
                carried_pipe_v3,
                bindings={"reduce": "triage_prov/2.0.0#reduce"},
                mandate="settle",
                expires="P30D",
            )
        with pytest.raises(PipelineError, match="replace_mandate='sec.ingest.mandate'"):
            compile_pipeline_definitions(
                cx,
                carried_pipe_v3,
                bindings={"reduce": "triage_prov/2.0.0#reduce"},
                mandate="settle",
                scope="from_pipeline",
                expires="P30D",
            )
        with pytest.raises(PipelineError, match="replace_mandate='sec.ingest.mandate'"):
            compile_pipeline_definitions(
                cx,
                carried_pipe_v3,
                bindings={"reduce": "triage_prov/2.0.0#reduce"},
                renew_mandate=True,
                mandate="settle",
                scope="from_pipeline",
                expires="P30D",
            )

        # Retire sec.ingest.mandate completely so sec.ingest.line has ZERO active Mandates.
        with cx.tx(because="Retire sec.ingest.mandate for M5 no-mandate test") as ret_tx:
            ret_tx.retire_mandate("sec.ingest.mandate")
        assert ret_tx.receipt is not None
        if ret_tx.receipt.status == "proposed":
            assert ret_tx.receipt.proposal_id is not None
            _approve_and_activate(cx, reviewer_key, ret_tx.receipt.proposal_id)
        cx.refresh()

        carried_pipe_v4 = cx.pipeline(
            "sec.ingest",
            inputs=[feed_in],
            outputs=SeededAdvisory.emit(cx),
            description="v4 carried pipeline with zero active Mandates.",
        )
        with pytest.raises(PipelineError, match="no active Mandate"):
            compile_pipeline_definitions(
                cx,
                carried_pipe_v4,
                bindings={"reduce": "triage_prov/2.0.0#reduce"},
                scope="from_pipeline",
            )
    finally:
        for _ in gen:
            pass
