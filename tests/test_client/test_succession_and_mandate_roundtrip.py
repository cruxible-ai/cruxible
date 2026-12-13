"""Commit 2 tests: succession mandate replacement, scope derivation, publish_provider ergonomics,
factual-only MandateState, Line enable=True, consumer_stalled dedup, and
dev.law/authored-card-write-roundtrip."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, get_args

import pytest
from fastapi.testclient import TestClient

from cruxible_client import (
    Cruxible,
    Field,
    Subject,
    TxRefusalError,
)
from cruxible_client.advanced import (
    PipelineError,
)
from cruxible_client.contracts.authoring.inputs import (
    LineInput,
    ProcedureMandateInput,
    QueryDefinitionInput,
)
from cruxible_client.contracts.authoring.models import (
    MandateConditionAuthoring,
    MandateScopeAuthoring,
)
from cruxible_client.contracts.get_reads import (
    GetClaimTypeCard,
    GetQueryCard,
)
from cruxible_client.contracts.operational_reads import (
    GetLineCard,
    GetMandateCard,
    MandateState,
)
from cruxible_client.contracts.procedure_mandates import ProcedureMandate
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.consumers.protocol import ConsumerHealth, ConsumerRepair
from cruxible_core.runtime import host_api
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.service.discovery.next import _consumer_stalled_items
from cruxible_core.service.discovery.operational import mandate_state
from tests.test_server.conftest import playbill_http  # noqa: F401
from tests.test_server.test_provider_installation import (  # noqa: F401
    installer_http,
)
from tests.test_server.test_provider_publish import publisher  # noqa: F401


class SucItemV1(Subject):
    kind: ClassVar[str] = "suc.item"
    status: Annotated[
        Literal["open", "triaged", "closed"],
        Field(role="normative", permitted_roles=("normative", "observation")),
    ]


class SucItemV2(Subject):
    kind: ClassVar[str] = "suc.item"
    status: Annotated[
        Literal["open", "triaged", "closed"],
        Field(role="normative", permitted_roles=("normative", "observation")),
    ]
    severity: Annotated[
        Literal["low", "high"] | None,
        Field(role="normative", permitted_roles=("normative", "observation")),
    ] = None


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
    )


def test_law_authored_card_write_roundtrip(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Enforces dev.law/authored-card-write-roundtrip (ci_test).

    1. MandateState exposes strictly the 5 factual states (no 'expiring', no expiring_soon field),
       and mandate_state() returns 'active' right up until expires_at.
    2. ProcedureMandate, Line, ClaimType, and QueryDefinition read cards round-trip cleanly into
       their corresponding authoring inputs (including MandateScope.binds -> binding_subject_role
       and ClaimType: / QueryDefinition: prefixes).
    """
    # 1. Factual 5-state MandateState contract invariant.
    assert set(get_args(MandateState)) == {
        "active",
        "not_yet_valid",
        "expired",
        "suspended",
        "retired",
    }
    assert "expiring_soon" not in GetMandateCard.model_fields

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, workspace)

    with cx.tx(because="Seed schema for authored card round-trip law") as tx:
        tx.schema(SucItemV2)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    # Author a pipeline (synthesizing a parameterized QueryDefinition), then read back
    # all four cards: QueryDefinition, ClaimType, Line, and ProcedureMandate.
    pipe = cx.pipeline(
        "suc.roundtrip",
        inputs=[cx.state_input("one_item", model=SucItemV2, subject="i1")],
        outputs=SucItemV2.emit(cx, role="normative"),
    )
    with cx.tx(because="Stage pipeline to create QueryDefinition and Procedure") as tx:
        tx.stage(pipe)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    # 2a. Read QueryDefinition card and round-trip into QueryDefinitionInput under a new name.
    q_card = cx.get("QueryDefinition:suc.roundtrip.state.one_item").value
    assert isinstance(q_card, GetQueryCard)
    assert q_card.definition is not None
    q_dump = q_card.definition.model_dump(mode="json", by_alias=True)
    q_dump.pop("lifecycle", None)
    if "identity" in q_dump:
        q_dump["identity"] = {"kind": "QueryDefinition", "name": "suc.roundtrip.cloned"}
    elif "name" in q_dump:
        q_dump["name"] = "suc.roundtrip.cloned"
    q_input = QueryDefinitionInput.model_validate(
        {"kind": "query_definition", "query_definition": q_dump}
    )
    with cx.tx(because="Round-trip QueryDefinition read card into authoring input") as tx:
        tx.add_definitions(q_input)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    # 2b. Read ClaimType card and verify it surfaces all authored metadata cleanly.
    ct_card = cx.get("ClaimType:suc.item.status").value
    assert isinstance(ct_card, GetClaimTypeCard)
    assert ct_card.predicate == "suc.item.status"
    assert ct_card.revision_evidence == "replace"
    assert set(ct_card.roles) == {"normative", "observation"}

    # 2c. Author a Procedure + Line + settle Mandate with condition + scope,
    # then round-trip GetMandateCard (scope.binds + ClaimType: + condition.query)
    # and GetLineCard directly into authoring inputs!
    from cruxible_client.contracts.authoring.inputs import ProcedureInput
    from cruxible_client.contracts.procedures.authored import ClaimsStep, ReadStep
    from tests.support.procedures import procedure_spec, ref

    proc_spec = procedure_spec(
        procedure="suc.rt_proc",
        input={},
        output={},
        steps=[
            ReadStep(
                read="one",
                query="suc.roundtrip.cloned",
                params={"subject_id": "i1"},
            ),
            ClaimsStep(
                for_each=ref("$steps.one.rows"),
                subject={
                    "kind": "suc.item",
                    "key": {"id": "i1"},
                    "create": "never",
                },
                claims=[
                    {
                        "type": "suc.item.status",
                        "value": "open",
                        "role": "normative",
                    }
                ],
            ),
        ],
    )
    with cx.tx(because="Author procedure, line, and conditioned settle mandate") as tx:
        tx.add_definitions(
            ProcedureInput(kind="procedure", spec=proc_spec),
            LineInput(
                kind="line",
                name="suc.rt_line",
                procedure_name="suc.rt_proc",
                max_authority="settle",
            ),
            ProcedureMandateInput(
                kind="procedure_mandate",
                name="suc.rt_mandate",
                line_name="suc.rt_line",
                grants="settle",
                namespace=("claims",),
                valid_from=datetime(2026, 1, 1, tzinfo=UTC),
                expires_at=datetime(2028, 1, 1, tzinfo=UTC),
                scope=(
                    MandateScopeAuthoring.model_validate(
                        {
                            "claim_type": "ClaimType:suc.item.status",
                            "changes": {
                                "create": {"basis": ["extracted", "derived"]},
                                "revise": {"basis": ["extracted", "derived"]},
                            },
                            "binds": "subject",
                        }
                    ),
                ),
                condition=MandateConditionAuthoring.model_validate(
                    {
                        "query": "QueryDefinition:suc.roundtrip.cloned",
                        "binding_parameter": "subject_id",
                        "required_fields": ["subject_id"],
                        "fallback": "propose",
                    }
                ),
            ),
        )
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    m_card = cx.get("ProcedureMandate:suc.rt_mandate").value
    assert isinstance(m_card, GetMandateCard)
    assert m_card.state == "active"
    assert m_card.scope[0].claim_type == "ClaimType:suc.item.status"
    assert m_card.scope[0].binds == "subject"
    assert m_card.condition is not None
    assert m_card.condition.query == "QueryDefinition:suc.roundtrip.cloned"

    # Factual-only mandate_state() returns "active" 1 second before expires_at, "expired" at it.
    m_proof = cx.get("ProcedureMandate:suc.rt_mandate", detail="proof").value
    assert isinstance(m_proof, dict)
    accepted_m = ProcedureMandate.model_validate(m_proof["envelope"])
    assert mandate_state(accepted_m, now=accepted_m.expires_at - timedelta(seconds=1)) == "active"
    assert mandate_state(accepted_m, now=accepted_m.expires_at) == "expired"
    assert mandate_state(accepted_m, now=accepted_m.valid_from - timedelta(seconds=1)) == (
        "not_yet_valid"
    )

    # Round-trip GetMandateCard.scope (both raw model instances and JSON dumps) + condition
    # directly into fresh ProcedureMandateInput without manual key renaming or prefix stripping!
    dumped_scope = [item.model_dump(mode="json") for item in m_card.scope]
    dumped_cond = m_card.condition.model_dump(mode="json")
    rt_from_dict = ProcedureMandateInput(
        kind="procedure_mandate",
        name="suc.rt_mandate_clone_dict",
        line_name=m_card.line.removeprefix("Line:").split("@")[0],
        grants=m_card.grants,
        namespace=m_card.namespace,
        valid_from=m_card.valid_from,
        expires_at=m_card.expires_at,
        scope=tuple(MandateScopeAuthoring.model_validate(s) for s in dumped_scope),
        condition=MandateConditionAuthoring.model_validate(dumped_cond),
    )
    rt_from_model = ProcedureMandateInput(
        kind="procedure_mandate",
        name="suc.rt_mandate_clone_model",
        line_name=m_card.line.removeprefix("Line:").split("@")[0],
        grants=m_card.grants,
        namespace=m_card.namespace,
        valid_from=m_card.valid_from,
        expires_at=m_card.expires_at,
        scope=tuple(MandateScopeAuthoring.model_validate(s) for s in m_card.scope),
        condition=MandateConditionAuthoring.model_validate(m_card.condition),
    )
    l_card = cx.get("Line:suc.rt_line").value
    assert isinstance(l_card, GetLineCard)
    rt_line = LineInput(
        kind="line",
        name="suc.rt_line_clone",
        procedure_name=l_card.procedure.removeprefix("Procedure:").split("@")[0],
        max_authority=l_card.authority,
        occurrence_epoch=l_card.occurrence_epoch,
    )
    with cx.tx(because="Commit round-tripped Mandate and Line authoring inputs") as tx:
        tx.add_definitions(rt_from_dict, rt_from_model, rt_line)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    with pytest.raises(ValueError, match="conflicting"):
        MandateScopeAuthoring.model_validate(
            {
                "claim_type": "suc.item.status",
                "changes": {"create": {"basis": ["extracted"]}},
                "binds": "object",
                "binding_subject_role": "subject",
            }
        )


@pytest.mark.parametrize("installer_http", [False], indirect=True)
def test_succession_mandate_replacement_publish_ergonomics_enable_and_outside_scope(
    publisher: tuple[Any, CruxibleClient, str, Any, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full live lifecycle covering:
    - ISO-8601 expires_at= string and enable=True on tx.stage() (skipped on awaiting_approval)
    - publish_provider() defaulting fn=self._fn.__name__, AST-checking fn BEFORE committing
      additive definitions, and refreshing pipe._coordinate on success
    - Same-identity renew_mandate=True failing fast client-side on missing ClaimTypes AND
      keeping carried_grant_must_propose untouched server-side
    - Trust-preserving replacement via explicit replace_mandate= AND auto-detected
      tx.retire_mandate() + fresh mandate_name= in one governed proposal
    - Runtime outside_mandate_scope surfacing missing ClaimType predicate names alongside CLM-*
    """
    http, client, instance_id, _reviewer, runtime = publisher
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

    cx = Cruxible._from_client(  # noqa: SLF001
        client,
        instance_id=instance_id,
        workspace=workspace,
    )

    with cx.tx(because="Seed V1 schema") as tx:
        tx.schema(SucItemV1)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    feed_file = workspace / "feed.json"
    feed_file.write_text(
        json.dumps({"items": [{"id": "i1", "status": "open", "severity": "high"}]}),
        encoding="utf-8",
    )

    # Reducer file intentionally has TWO public top-level functions: helper_norm + build_rows_v1.
    # Binding fn=build_rows_v1 on PipelineDraft lets publish_provider() default fn="build_rows_v1"!
    reducer_v1 = tmp_path / "reducer_v1.py"
    reducer_v1.write_text(
        "def helper_norm(val):\n"
        "    return str(val).strip()\n\n"
        "def build_rows_v1(feed):\n"
        "    data = feed.json()\n"
        "    return [{'id': helper_norm(r['id']), 'status': r['status']} for r in data['items']]\n",
        encoding="utf-8",
    )

    def build_rows_v1(feed: Any) -> list[dict[str, Any]]:
        return [{"id": r["id"], "status": r["status"]} for r in feed.json()["items"]]

    pipe_v1 = cx.pipeline(
        "suc.triage",
        inputs=[
            cx.file_input(
                "feed",
                path="feed.json",
                capture_contract="suc.feed_raw",
                logical_source="suc.feed",
            )
        ],
        outputs=SucItemV1.emit(cx, role="normative"),
        fn=build_rows_v1,
    )
    with cx.tx(because="Stage initial pipeline procedure") as tx:
        tx.stage(pipe_v1)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    # publish_provider defaults fn=build_rows_v1 (required here because of helper_norm!)
    # AND refreshes pipe_v1._coordinate so tx.stage(pipe_v1, ...) works immediately!
    pub1 = pipe_v1.publish_provider(reducer_v1, runtime_wheel=runtime)
    assert pub1.install.status == "ready"

    # Stage Line + settle Mandate m1 with ISO-8601 expires_at= and enable=True!
    with cx.tx(because="Bind line and settle mandate m1 with ISO expires_at and enable=True") as tx:
        tx.stage(
            pipe_v1,
            provider=pub1.install.build,
            mandate="settle",
            mandate_name="m1",
            expires_at="2028-06-01T00:00:00Z",
            enable=True,
        )
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    line_card_v1 = cx.get("Line:suc.triage").value
    assert isinstance(line_card_v1, GetLineCard)
    assert len(line_card_v1.enablements) >= 1
    assert line_card_v1.enablements[0].state == "running"

    run1 = cx.line("suc.triage").run()
    assert run1.gate_outcome is not None and run1.gate_outcome.status == "settled"
    assert cx.get(SucItemV1, "i1").status == "open"

    # Now expand schema to SucItemV2 (adds severity) and prepare V2 pipeline.
    with cx.tx(because="Add severity field to suc.item schema") as tx:
        tx.schema(SucItemV2)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    reducer_v2 = tmp_path / "reducer_v2.py"
    reducer_v2.write_text(
        "def helper_clean(x):\n"
        "    return x\n\n"
        "def build_rows_v2(feed):\n"
        "    data = feed.json()\n"
        "    return [\n"
        "        {'id': r['id'], 'status': r['status'], 'severity': r['severity']}\n"
        "        for r in data['items']\n"
        "    ]\n",
        encoding="utf-8",
    )

    def build_rows_v2(feed: Any) -> list[dict[str, Any]]:
        return [
            {"id": r["id"], "status": r["status"], "severity": r["severity"]}
            for r in feed.json()["items"]
        ]

    pipe_v2 = cx.pipeline(
        "suc.triage",
        inputs=[
            cx.file_input(
                "feed",
                path="feed.json",
                capture_contract="suc.feed_raw",
                logical_source="suc.feed",
            )
        ],
        outputs=SucItemV2.emit(cx, role="normative"),
        fn=build_rows_v2,
    )

    # 1. Invalid fn= fails BEFORE committing additive shape definitions (zero half-generation!).
    head_before_bad_fn = client.head(instance_id).coordinate
    assert head_before_bad_fn is not None
    with pytest.raises(PipelineError, match="not found as a top-level function"):
        pipe_v2.publish_provider(reducer_v2, fn="does_not_exist", runtime_wheel=runtime)
    head_after_bad_fn = client.head(instance_id).coordinate
    assert head_after_bad_fn is not None
    assert head_after_bad_fn.git_oid == head_before_bad_fn.git_oid

    # 2. Valid publish_provider defaults fn="build_rows_v2" and refreshes pipe_v2._coordinate!
    pub2 = pipe_v2.publish_provider(reducer_v2, runtime_wheel=runtime)
    assert pub2.install.status == "ready"
    head_after_pub2 = client.head(instance_id).coordinate
    assert head_after_pub2 is not None
    assert pipe_v2.coordinate.git_oid == head_after_pub2.git_oid

    # 3. Same-identity renewal with default scope="preserve" fails fast client-side naming
    # the exact missing ClaimType `suc.item.severity`!
    with pytest.raises(PipelineError, match=r"suc\.item\.severity"):
        with cx.tx(because="Try same-identity renew with stale preserved scope") as tx:
            tx.stage(
                pipe_v2,
                provider=pub2.install.build,
                renew_mandate=True,
                expires="P30D",
            )

    # 4. Same-identity silent carry (unchanged valid_from across a Line move) STILL hits the
    # server's untouched carried_grant_must_propose law!
    m1_before = cx.get("ProcedureMandate:m1").value
    assert isinstance(m1_before, GetMandateCard)
    with pytest.raises(TxRefusalError) as carried_err:
        with cx.tx(because="Try silently carrying m1 with unchanged valid_from") as tx:
            tx.stage(
                pipe_v2,
                provider=pub2.install.build,
                renew_mandate=True,
                scope="from_pipeline",
                valid_from=m1_before.valid_from,
                expires_at=m1_before.expires_at,
            )
    assert "carried_grant_must_propose" in str(carried_err.value)

    # 5. enable=True does NOT call enable_line() when accept="never" (status="proposed")!
    with cx.tx(
        because="Propose replacement m1_pending without landing",
        accept="never",
    ) as tx_pending:
        tx_pending.stage(
            pipe_v2,
            provider=pub2.install.build,
            replace_mandate="m1",
            mandate="settle",
            mandate_name="m1_pending",
            expires_at="2028-09-01T00:00:00Z",
            enable=True,
        )
    assert tx_pending.receipt is not None
    assert tx_pending.receipt.status == "proposed"
    assert tx_pending.receipt.proposal_id is not None

    # 6. First test runtime outside_mandate_scope with an explicit narrower scope (only status)!
    with cx.tx(because="Replace m1 with narrow m1_narrow covering only status") as tx_narrow:
        tx_narrow.stage(
            pipe_v2,
            provider=pub2.install.build,
            replace_mandate="m1",
            mandate="settle",
            mandate_name="m1_narrow",
            expires_at="2028-09-01T00:00:00Z",
            scope=[
                {
                    "claim_type": "ClaimType:suc.item.status",
                    "changes": {
                        "create": {"basis": ["extracted", "derived"]},
                        "revise": {"basis": ["extracted", "derived"]},
                    },
                    "binds": "subject",
                }
            ],
            enable=True,
        )
    assert tx_narrow.receipt is not None and tx_narrow.receipt.status == "accepted"
    m1_retired = cx.get("ProcedureMandate:m1").value
    assert isinstance(m1_retired, GetMandateCard) and m1_retired.state == "retired"

    run_narrow = cx.line("suc.triage").run()
    assert run_narrow.gate_outcome is not None
    assert run_narrow.gate_outcome.status == "review_required"
    assert run_narrow.gate_outcome.cause == "outside_mandate_scope"
    # ClaimType predicate name is surfaced right in GateOutcome.message and affected_identities!
    assert "suc.item.severity" in (run_narrow.gate_outcome.message or "")
    assert "ClaimType:suc.item.severity" in run_narrow.gate_outcome.affected_identities
    assert any("/CLM-" in ident for ident in run_narrow.gate_outcome.affected_identities)

    # 7. Auto-detected tx.retire_mandate("m1_narrow") + tx.stage(..., mandate_name="m1b",
    # default scope="from_pipeline", enable=True) in one governed proposal!
    pipe_v2_again = cx.pipeline(
        "suc.triage",
        inputs=[
            cx.file_input(
                "feed",
                path="feed.json",
                capture_contract="suc.feed_raw",
                logical_source="suc.feed",
            )
        ],
        outputs=SucItemV2.emit(cx, role="normative"),
        fn=build_rows_v2,
    )
    with cx.tx(because="Retire narrow mandate and mint full m1b via auto-detection") as tx_auto:
        tx_auto.retire_mandate("m1_narrow")
        tx_auto.stage(
            pipe_v2_again,
            provider=pub2.install.build,
            mandate="settle",
            mandate_name="m1b",
            expires_at="2028-10-01T00:00:00Z",
            valid_from="2026-01-01T00:00:00Z",
            enable=True,
        )
    assert tx_auto.receipt is not None and tx_auto.receipt.status == "accepted"
    m1b_card = cx.get("ProcedureMandate:m1b").value
    assert isinstance(m1b_card, GetMandateCard)
    assert m1b_card.state == "active"
    assert {s.claim_type for s in m1b_card.scope} == {
        "ClaimType:suc.item.status",
        "ClaimType:suc.item.severity",
    }
    line_card_v2 = cx.get("Line:suc.triage").value
    assert isinstance(line_card_v2, GetLineCard)
    assert any(e.state == "running" for e in line_card_v2.enablements)

    # Live Line run now settles BOTH status and severity cleanly!
    run2 = cx.line("suc.triage").run()
    assert run2.gate_outcome is not None and run2.gate_outcome.status == "settled"
    item_after = cx.get(SucItemV2, "i1")
    assert item_after.status == "open"
    assert item_after.severity == "high"


def test_next_deduplicates_consumer_stalled_against_line_disabled_by_upgrade() -> None:
    """_consumer_stalled_items omits stopped line-arm items for Lines already carrying
    line_disabled_by_upgrade, while keeping stalled arms and unrelated stopped arms."""
    enable_repair = ConsumerRepair(
        operation="cruxible.line.enable",
        required_change="enable_the_line_again_under_a_current_credential_and_version",
        arguments={"line": "sec.triage"},
    )
    dispatch_repair = ConsumerRepair(
        operation="cruxible.line.dispatch",
        required_change="dispatch_the_line_to_read_why_its_work_is_blocked",
        arguments={"line": "sec.other"},
    )
    healths = (
        ConsumerHealth(
            kind="lines",
            consumer_id="Line:sec.triage",
            state="stopped",
            repair=enable_repair,
            detail={"stop_reason": "line_upgraded"},
        ),
        ConsumerHealth(
            kind="lines",
            consumer_id="Line:sec.unrelated",
            state="stopped",
            repair=ConsumerRepair(
                operation="cruxible.line.enable",
                required_change="enable_the_line_again_under_a_current_credential_and_version",
                arguments={"line": "sec.unrelated"},
            ),
            detail={"stop_reason": "credential_revoked"},
        ),
        ConsumerHealth(
            kind="lines",
            consumer_id="Line:sec.other",
            state="stalled",
            repair=dispatch_repair,
            detail={},
        ),
    )
    # Without exclusion, all 3 emit consumer_stalled.
    all_items = _consumer_stalled_items(healths)
    assert [item.subject_identity for item in all_items] == [
        "Line:sec.triage",
        "Line:sec.unrelated",
        "Line:sec.other",
    ]

    # When Line:sec.triage already has line_disabled_by_upgrade, its stopped consumer_stalled
    # duplicate is suppressed while Line:sec.unrelated (stopped) and Line:sec.other (stalled) stay.
    deduped = _consumer_stalled_items(
        healths,
        exclude_stopped_lines=frozenset({"Line:sec.triage", "Line:sec.other"}),
    )
    assert [item.subject_identity for item in deduped] == [
        "Line:sec.unrelated",
        "Line:sec.other",
    ]


@pytest.mark.parametrize("installer_http", [False], indirect=True)
def test_pipeline_publication_retry_after_interruption_auto_accept(
    publisher: tuple[Any, CruxibleClient, str, Any, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Successor adding a model input recovers cleanly across interruption and draft retries."""
    from cruxible_core.cli import provider_publish as pp_mod

    _http, client, instance_id, _reviewer, runtime = publisher
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    host_api.attach_workspace(instance_id, str(ws))
    operator = get_playbill_manager().provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(ws.resolve()),)}),
    )
    feed_path = ws / "feed.json"
    feed_path.write_text(
        json.dumps({"items": [{"id": "i1", "status": "open", "severity": "high"}]}),
        encoding="utf-8",
    )

    cx = Cruxible._from_client(  # noqa: SLF001
        client,
        instance_id=instance_id,
        workspace=ws,
    )

    with cx.tx(because="Seed V1 schema for publish retry test") as tx:
        tx.schema(SucItemV1)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    reducer_v1 = tmp_path / "reducer_v1.py"
    reducer_v1.write_text(
        "def build_rows_v1(feed):\n"
        "    data = feed.json()\n"
        "    return [{'id': r['id'], 'status': r['status']} for r in data['items']]\n",
        encoding="utf-8",
    )

    def build_rows_v1(feed: Any) -> list[dict[str, Any]]:
        return [{"id": r["id"], "status": r["status"]} for r in feed.json()["items"]]

    pipe_v1 = cx.pipeline(
        "suc.triage",
        inputs=[
            cx.file_input(
                "feed",
                path="feed.json",
                capture_contract="suc.feed_raw",
                logical_source="suc.feed",
            )
        ],
        outputs=SucItemV1.emit(cx, role="normative"),
        fn=build_rows_v1,
    )
    with cx.tx(because="Register initial V1 pipeline") as tx:
        tx.stage(pipe_v1)
    pub1 = pipe_v1.publish_provider(reducer_v1, runtime_wheel=runtime)
    assert pub1.install.status == "ready"
    with cx.tx(because="Bind V1 Line and settle Mandate m1") as tx:
        tx.stage(
            pipe_v1,
            provider=pub1.install.build,
            mandate="settle",
            mandate_name="m1",
            expires_at="2028-06-01T00:00:00Z",
            enable=True,
        )
    run1 = cx.line("suc.triage").run()
    assert run1.gate_outcome is not None and run1.gate_outcome.status == "settled"
    assert cx.get(SucItemV1, "i1").status == "open"

    with cx.tx(because="Add severity field to suc.item schema") as tx:
        tx.schema(SucItemV2)

    reducer_v2 = tmp_path / "reducer_v2.py"
    reducer_v2.write_text(
        "def build_rows_v2(feed, existing):\n"
        "    by_id = {row['subject_id']: row for row in existing}\n"
        "    rows = []\n"
        "    for r in feed.json()['items']:\n"
        "        prior = by_id.get(r['id'])\n"
        "        status = 'triaged' if prior and prior.get('status') == 'open' else r['status']\n"
        "        rows.append({'id': r['id'], 'status': status, 'severity': r['severity']})\n"
        "    return rows\n",
        encoding="utf-8",
    )

    def build_rows_v2(feed: Any, existing: Any) -> list[dict[str, Any]]:
        by_id = {row["subject_id"]: row for row in existing}
        rows: list[dict[str, Any]] = []
        for r in feed.json()["items"]:
            prior = by_id.get(r["id"])
            status = "triaged" if prior and prior.get("status") == "open" else r["status"]
            rows.append({"id": r["id"], "status": status, "severity": r["severity"]})
        return rows

    def make_v2() -> Any:
        return cx.pipeline(
            "suc.triage",
            inputs=[
                cx.file_input(
                    "feed",
                    path="feed.json",
                    capture_contract="suc.feed_raw",
                    logical_source="suc.feed",
                ),
                cx.state_input("existing", model=SucItemV2),
            ],
            outputs=SucItemV2.emit(cx, role="normative"),
            fn=build_rows_v2,
        )

    pipe_v2 = make_v2()
    from cruxible_client import TxReceipt

    # 1. Dry run before provider definitions land returns a preflight TxReceipt (no wheel build).
    head_before_dry = client.head(instance_id).coordinate
    proposals_before_dry = {p.proposal_id for p in client.list_proposals(instance_id).entries}
    pre_defs_preview = pipe_v2.publish_provider(reducer_v2, runtime_wheel=runtime, dry_run=True)
    assert isinstance(pre_defs_preview, TxReceipt)
    assert pre_defs_preview.status in ("would_accept", "would_await_approval")
    assert pre_defs_preview.proposal_id is None
    assert client.head(instance_id).coordinate == head_before_dry
    assert {
        p.proposal_id for p in client.list_proposals(instance_id).entries
    } == proposals_before_dry

    # 2. Simulate interruption right AFTER definitions.submit() lands, before wheel install.
    real_publish = pp_mod.publish_provider_file
    fail_once = {"armed": True}

    def _interrupt_once(*args: Any, **kwargs: Any) -> Any:
        if fail_once["armed"]:
            fail_once["armed"] = False
            raise RuntimeError("simulated interruption between definitions and wheel install")
        return real_publish(*args, **kwargs)

    monkeypatch.setattr(pp_mod, "publish_provider_file", _interrupt_once)
    with pytest.raises(RuntimeError, match="simulated interruption"):
        pipe_v2.publish_provider(reducer_v2, runtime_wheel=runtime)

    # Same-draft retry after mid-publish interruption succeeds without stale-coordinate or
    # empty-changeset ValueError.
    pub2 = pipe_v2.publish_provider(reducer_v2, runtime_wheel=runtime)
    assert pub2.install.status == "ready"
    head_after_pub2 = client.head(instance_id).coordinate
    assert head_after_pub2 is not None
    assert pipe_v2.coordinate.git_oid == head_after_pub2.git_oid
    assert pipe_v2.plan().created_artifacts == ("QueryDefinition:suc.triage.state.existing",)
    assert "Procedure:suc.triage" in pipe_v2.plan().revised_artifacts

    # 3. Simulate restart BEFORE tx.stage: fresh draft has ONLY QueryDefinition left to create.
    pipe_v2_fresh = make_v2()
    assert pipe_v2_fresh.plan().created_artifacts == ("QueryDefinition:suc.triage.state.existing",)
    assert "Procedure:suc.triage" in pipe_v2_fresh.plan().revised_artifacts

    proposals_after_pub2 = {p.proposal_id for p in client.list_proposals(instance_id).entries}

    # Both fresh-draft and same-draft dry runs succeed without empty changeset ValueError or
    # creating any proposal.
    fresh_dry = pipe_v2_fresh.publish_provider(reducer_v2, runtime_wheel=runtime, dry_run=True)
    same_dry = pipe_v2.publish_provider(reducer_v2, runtime_wheel=runtime, dry_run=True)
    assert fresh_dry.install.build == pub2.install.build
    assert same_dry.install.build == pub2.install.build
    assert client.head(instance_id).coordinate == head_after_pub2
    assert {
        p.proposal_id for p in client.list_proposals(instance_id).entries
    } == proposals_after_pub2

    # Both fresh-draft and same-draft publish retries succeed idempotently with zero new
    # proposals and zero throwaway builds.
    pub2_fresh = pipe_v2_fresh.publish_provider(reducer_v2, runtime_wheel=runtime)
    pub2_same = pipe_v2.publish_provider(reducer_v2, runtime_wheel=runtime)
    assert pub2_fresh.install.status == "ready"
    assert pub2_fresh.install.build == pub2.install.build
    assert pub2_same.install.status == "ready"
    assert pub2_same.install.build == pub2.install.build
    assert client.head(instance_id).coordinate == head_after_pub2
    assert {
        p.proposal_id for p in client.list_proposals(instance_id).entries
    } == proposals_after_pub2

    # 4. Final stage from fresh draft lands QueryDefinition + Procedure + carried Line +
    # replaced Mandate cleanly without duplicate authority, and live run uses `existing`.
    with cx.tx(because="Stage V2 successor from fresh draft after retry") as tx:
        tx.stage(
            pipe_v2_fresh,
            provider=pub2_fresh.install.build,
            replace_mandate="m1",
            mandate="settle",
            mandate_name="m2",
            expires_at="2028-09-01T00:00:00Z",
            enable=True,
        )
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    m1_card = cx.get("ProcedureMandate:m1").value
    m2_card = cx.get("ProcedureMandate:m2").value
    assert isinstance(m1_card, GetMandateCard) and m1_card.state == "retired"
    assert isinstance(m2_card, GetMandateCard) and m2_card.state == "active"
    live_mandates = [
        row["name"] for row in cx.query("ProcedureMandate").rows if row.get("lifecycle") == "live"
    ]
    assert live_mandates == ["m2"]

    run2 = cx.line("suc.triage").run()
    assert run2.gate_outcome is not None and run2.gate_outcome.status == "settled"
    item_after = cx.get(SucItemV2, "i1")
    # 'open' -> 'triaged' proves the live model state input `existing` ran and was preserved!
    assert item_after.status == "triaged"
    assert item_after.severity == "high"


@pytest.mark.parametrize("installer_http", [True], indirect=True)
def test_pipeline_publication_retry_after_interruption_review_required(
    publisher: tuple[Any, CruxibleClient, str, Any, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under review-required policy, rejection, approval, and post-publish restart all recover."""
    from tests.test_server.test_playbill_sdk_demo_world import _approve_and_activate

    http, client, instance_id, reviewer, runtime = publisher
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    host_api.attach_workspace(instance_id, str(ws))
    operator = get_playbill_manager().provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(ws.resolve()),)}),
    )
    feed_path = ws / "feed.json"
    feed_path.write_text(
        json.dumps({"items": [{"id": "i1", "status": "open", "severity": "high"}]}),
        encoding="utf-8",
    )

    cx = Cruxible._from_client(  # noqa: SLF001
        client,
        instance_id=instance_id,
        workspace=ws,
    )

    def accept(proposal_id: str | None) -> None:
        assert proposal_id is not None
        _approve_and_activate(http, instance_id, reviewer, proposal_id)
        cx.refresh()

    for pending in client.list_proposals(instance_id).entries:
        if pending.status not in {"activated", "accepted", "superseded", "withdrawn", "rejected"}:
            accept(pending.proposal_id)

    with cx.tx(because="Seed V1 schema under review policy", accept="never") as tx:
        tx.schema(SucItemV1)
    assert tx.receipt is not None
    accept(tx.receipt.proposal_id)

    reducer_v1 = tmp_path / "reducer_v1.py"
    reducer_v1.write_text(
        "def build_rows_v1(feed):\n"
        "    data = feed.json()\n"
        "    return [{'id': r['id'], 'status': r['status']} for r in data['items']]\n",
        encoding="utf-8",
    )

    def build_rows_v1(feed: Any) -> list[dict[str, Any]]:
        return [{"id": r["id"], "status": r["status"]} for r in feed.json()["items"]]

    pipe_v1 = cx.pipeline(
        "suc.triage",
        inputs=[
            cx.file_input(
                "feed",
                path="feed.json",
                capture_contract="suc.feed_raw",
                logical_source="suc.feed",
            )
        ],
        outputs=SucItemV1.emit(cx, role="normative"),
        fn=build_rows_v1,
    )
    with cx.tx(because="Register initial V1 pipeline", accept="never") as tx:
        tx.stage(pipe_v1)
    assert tx.receipt is not None
    accept(tx.receipt.proposal_id)

    pub1 = pipe_v1.publish_provider(reducer_v1, runtime_wheel=runtime)
    assert pub1.install.status == "awaiting_approval"
    accept(pub1.install.proposal_id)

    with cx.tx(because="Bind V1 Line and settle Mandate m1", accept="never") as tx:
        tx.stage(
            cx.pipeline(
                "suc.triage",
                inputs=[
                    cx.file_input(
                        "feed",
                        path="feed.json",
                        capture_contract="suc.feed_raw",
                        logical_source="suc.feed",
                    )
                ],
                outputs=SucItemV1.emit(cx, role="normative"),
                fn=build_rows_v1,
            ),
            provider=pub1.install.build,
            mandate="settle",
            mandate_name="m1",
            expires_at="2028-06-01T00:00:00Z",
        )
    assert tx.receipt is not None
    accept(tx.receipt.proposal_id)
    cx.line("suc.triage").enable()
    run1 = cx.line("suc.triage").run()
    assert run1.gate_outcome is not None and run1.gate_outcome.status == "settled"

    with cx.tx(because="Add severity field to suc.item schema", accept="never") as tx:
        tx.schema(SucItemV2)
    assert tx.receipt is not None
    accept(tx.receipt.proposal_id)

    reducer_v2 = tmp_path / "reducer_v2.py"
    reducer_v2.write_text(
        "def build_rows_v2(feed, existing):\n"
        "    by_id = {row['subject_id']: row for row in existing}\n"
        "    rows = []\n"
        "    for r in feed.json()['items']:\n"
        "        prior = by_id.get(r['id'])\n"
        "        status = 'triaged' if prior and prior.get('status') == 'open' else r['status']\n"
        "        rows.append({'id': r['id'], 'status': status, 'severity': r['severity']})\n"
        "    return rows\n",
        encoding="utf-8",
    )

    def build_rows_v2(feed: Any, existing: Any) -> list[dict[str, Any]]:
        by_id = {row["subject_id"]: row for row in existing}
        rows: list[dict[str, Any]] = []
        for r in feed.json()["items"]:
            prior = by_id.get(r["id"])
            status = "triaged" if prior and prior.get("status") == "open" else r["status"]
            rows.append({"id": r["id"], "status": status, "severity": r["severity"]})
        return rows

    def make_v2() -> Any:
        return cx.pipeline(
            "suc.triage",
            inputs=[
                cx.file_input(
                    "feed",
                    path="feed.json",
                    capture_contract="suc.feed_raw",
                    logical_source="suc.feed",
                ),
                cx.state_input("existing", model=SucItemV2),
            ],
            outputs=SucItemV2.emit(cx, role="normative"),
            fn=build_rows_v2,
        )

    proc_before = cx._get("Procedure:suc.triage", "proof", None, None).proof  # noqa: SLF001
    assert isinstance(proc_before, dict)
    head_before_v2 = client.head(instance_id).coordinate

    from cruxible_client import TxReceipt

    # 1. Dry run submits nothing and builds no wheel.
    draft_v2 = make_v2()
    dry1 = draft_v2.publish_provider(reducer_v2, runtime_wheel=runtime, dry_run=True)
    assert isinstance(dry1, TxReceipt)
    assert dry1.status in ("would_accept", "would_await_approval")
    assert dry1.proposal_id is None
    assert client.head(instance_id).coordinate == head_before_v2

    # 2. Submit provider definitions -> awaiting approval (no wheel build, Procedure untouched).
    defs1 = draft_v2.publish_provider(reducer_v2, runtime_wheel=runtime)
    assert isinstance(defs1, TxReceipt)
    assert defs1.status == "proposed" and defs1.proposal_id is not None
    assert (
        cx._get("Procedure:suc.triage", "proof", None, None).proof["artifact_digest"]
        == (  # noqa: SLF001
            proc_before["artifact_digest"]
        )
    )

    # 3. Withdraw defs1 and restart with fresh draft -> re-submits definitions cleanly.
    client.withdraw_proposal(instance_id, defs1.proposal_id, reason="Retry definitions cleanly")
    assert client.head(instance_id).coordinate == head_before_v2
    defs2 = make_v2().publish_provider(reducer_v2, runtime_wheel=runtime)
    assert isinstance(defs2, TxReceipt)
    assert defs2.status == "proposed" and defs2.proposal_id is not None
    accept(defs2.proposal_id)

    # 4. After definitions are approved, fresh draft has ONLY QueryDefinition left to create.
    candidate = make_v2()
    assert candidate.plan().created_artifacts == ("QueryDefinition:suc.triage.state.existing",)
    assert "Procedure:suc.triage" in candidate.plan().revised_artifacts

    proposals_before_wheel = {p.proposal_id for p in client.list_proposals(instance_id).entries}
    # Dry run must NOT raise empty-changeset ValueError or create a proposal.
    dry2 = candidate.publish_provider(reducer_v2, runtime_wheel=runtime, dry_run=True)
    assert dry2.install.status == "would_install"
    assert dry2.install.proposal_id is None
    assert {
        p.proposal_id for p in client.list_proposals(instance_id).entries
    } == proposals_before_wheel

    # Publish wheel submits exactly ONE install proposal (no empty definitions proposal).
    pub2 = candidate.publish_provider(reducer_v2, runtime_wheel=runtime)
    assert pub2.install.status == "awaiting_approval"
    assert pub2.install.proposal_id is not None
    proposals_after_wheel = {p.proposal_id for p in client.list_proposals(instance_id).entries}
    assert proposals_after_wheel - proposals_before_wheel == {pub2.install.proposal_id}
    accept(pub2.install.proposal_id)

    # 5. Restart BEFORE tx.stage: retrying publish_provider on fresh draft is idempotent with
    # zero new proposals and zero throwaway builds.
    head_after_install = client.head(instance_id).coordinate
    proposals_after_install = {p.proposal_id for p in client.list_proposals(instance_id).entries}
    after_restart = make_v2()
    pub2_retry = after_restart.publish_provider(reducer_v2, runtime_wheel=runtime)
    assert pub2_retry.install.status == "ready"
    assert pub2_retry.install.build == pub2.install.build
    assert client.head(instance_id).coordinate == head_after_install
    assert {
        p.proposal_id for p in client.list_proposals(instance_id).entries
    } == proposals_after_install

    # 6. Final stage carries Line, demotes Mandate safely to propose (no silent authority gain),
    # then explicit renewal restores settle and live run consumes `existing`.
    with cx.tx(because="Stage V2 successor under review policy", accept="never") as tx:
        tx.stage(after_restart, carry_lines=True, provider=pub2_retry.install.build)
    assert tx.receipt is not None
    accept(tx.receipt.proposal_id)
    mandate_after_stage = cx._get("ProcedureMandate:m1", "proof", None, None).proof["envelope"]  # noqa: SLF001
    assert mandate_after_stage["grants"] == "propose"
    live_mandates = [
        row["name"] for row in cx.query("ProcedureMandate").rows if row.get("lifecycle") == "live"
    ]
    assert live_mandates == ["m1"]

    with cx.tx(
        at="head",
        because="Explicitly authorize V2 build to settle expanded scope",
        accept="never",
    ) as renew_tx:
        renew_tx.renew_mandate(
            "m1",
            grants="settle",
            expires="P30D",
            scope=[
                {
                    "claim_type": "ClaimType:suc.item.status",
                    "changes": {
                        "create": {"basis": ["extracted", "derived"]},
                        "revise": {"basis": ["extracted", "derived"]},
                    },
                    "binds": "subject",
                },
                {
                    "claim_type": "ClaimType:suc.item.severity",
                    "changes": {
                        "create": {"basis": ["extracted", "derived"]},
                        "revise": {"basis": ["extracted", "derived"]},
                    },
                    "binds": "subject",
                },
            ],
        )
    assert renew_tx.receipt is not None
    accept(renew_tx.receipt.proposal_id)

    cx.line("suc.triage").enable()
    run2 = cx.line("suc.triage").run()
    assert run2.gate_outcome is not None and run2.gate_outcome.status == "settled"
    item_after = cx.get(SucItemV2, "i1")
    assert item_after.status == "triaged"
    assert item_after.severity == "high"


def test_discover_succession_raises_pipeline_error_on_dependency_proof_read_failure(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """W2A R1 #3: proof read failure on a discovered Line or Mandate raises PipelineError."""

    from cruxible_client.authoring.automation import (
        _compute_succession_closure,
        _head_coordinate,
    )
    from cruxible_client.contracts.authoring.inputs import ProcedureInput
    from cruxible_client.contracts.procedures.authored import ClaimsStep, ReadStep
    from tests.support.procedures import procedure_spec, ref

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, workspace)

    with cx.tx(because="Seed schema for succession read failure test") as tx:
        tx.schema(SucItemV1)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    pipe = cx.pipeline(
        "suc.daily_q",
        inputs=[cx.state_input("one_item", model=SucItemV1, subject="i1")],
        outputs=SucItemV1.emit(cx, role="normative"),
    )
    with cx.tx(because="Stage query for slot-free procedure") as tx:
        tx.stage(pipe)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    proc_spec = procedure_spec(
        procedure="suc.daily",
        input={},
        output={},
        steps=[
            ReadStep(
                read="rows",
                query="suc.daily_q.state.one_item",
                params={"subject_id": "i1"},
            ),
            ClaimsStep(
                claims=[{"type": "suc.item.status", "value": "triaged", "role": "normative"}],
                for_each=ref("$steps.rows.rows"),
                subject={"kind": "suc.item", "key": {"id": "i1"}, "create": "never"},
            ),
        ],
    )
    with cx.tx(because="Author slot-free procedure, line, and mandate") as tx:
        tx.add_definitions(
            ProcedureInput(kind="procedure", spec=proc_spec),
            LineInput(
                kind="line",
                name="suc.daily",
                procedure_name="suc.daily",
                max_authority="propose",
            ),
            ProcedureMandateInput(
                kind="procedure_mandate",
                name="m.daily",
                line_name="suc.daily",
                grants="propose",
                namespace=("claims",),
                expires="P30D",
            ),
        )
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    orig_get = Cruxible._get  # noqa: SLF001

    def fail_line_proof(
        self: Cruxible, ref: str, detail: Any = None, range_: Any = None, at: Any = None
    ) -> Any:
        if ref == "Line:suc.daily" and detail == "proof":
            raise TimeoutError("simulated timeout reading Line:suc.daily")
        return orig_get(self, ref, detail, range_, at)

    coord = _head_coordinate(cx)
    monkeypatch.setattr(Cruxible, "_get", fail_line_proof)
    with pytest.raises(PipelineError, match="Line:suc.daily"):
        _compute_succession_closure(
            cx,
            name="suc.daily",
            coordinate=coord,
            procedure=proc_spec,
            carry_lines=True,
            renew_mandate=False,
        )

    def fail_mandate_proof(
        self: Cruxible, ref: str, detail: Any = None, range_: Any = None, at: Any = None
    ) -> Any:
        if ref == "ProcedureMandate:m.daily" and detail == "proof":
            raise TimeoutError("simulated timeout reading ProcedureMandate:m.daily")
        return orig_get(self, ref, detail, range_, at)

    monkeypatch.setattr(Cruxible, "_get", fail_mandate_proof)
    with pytest.raises(PipelineError, match="ProcedureMandate:m.daily"):
        _compute_succession_closure(
            cx,
            name="suc.daily",
            coordinate=coord,
            procedure=proc_spec,
            carry_lines=True,
            renew_mandate=False,
        )
