"""Wave 2 F5.3: Single-transaction automation succession and governance-enforced Mandate renewal."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Field, Subject
from cruxible_client.advanced import PipelineError
from cruxible_client.authoring.procedures import Sequence as ProcedureSequence
from cruxible_client.authoring.procedures import item
from cruxible_client.contracts.authoring.inputs import (
    CaptureContractInput,
    ContractInput,
    LineInput,
    ProcedureMandateInput,
    TriggerInput,
)
from cruxible_client.contracts.authoring.models import MandateScopeAuthoring
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.procedure_mandates import ProcedureMandate
from cruxible_client.contracts.procedures.authored import ClaimsSubjectSpec, ClaimTemplateSpec
from cruxible_client.contracts.procedures.line_specs import LineSpec
from cruxible_client.contracts.triggers import CadenceSchedule
from cruxible_client.transport.http import CruxibleClient
from tests.test_server.conftest import _playbill_http


class _SecAdvisory(Subject):
    kind: ClassVar[str] = "sec.advisory"
    slug: Annotated[str, Field(key=True, max_len=32)]
    status: Annotated[
        Literal["affected", "not_affected"],
        Field(role="observation", contracts=("sec.raw_source",)),
    ]
    note: Annotated[
        str | None,
        Field(max_len=256, role="observation", contracts=("sec.raw_source",)),
    ] = None


def _connect(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime.now(UTC),
    )


def _approve_and_activate(cx: Cruxible, reviewer_key: Path, proposal_id: str) -> None:
    prop = cx.proposal(proposal_id)
    reviewed = prop.review()
    prop.approve(signer=cx.signer("reviewer", key=reviewer_key), reviewed=reviewed, hold=True)
    act = prop.activate()
    assert act.status == "accepted", act


def _bootstrap_independent_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, TestClient, str, Path, Cruxible]:
    gen = _playbill_http(tmp_path, monkeypatch, require_independent_approval=True)
    client, instance_id, reviewer_key = next(gen)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)
    for entry in cx._client.list_proposals(instance_id, status="open").entries:
        if entry.accepted_generation is None:
            _approve_and_activate(cx, reviewer_key, entry.proposal_id)
    return gen, client, instance_id, reviewer_key, cx


def _seed_automation_world(cx: Cruxible, reviewer_key: Path) -> None:
    """Seed advisory world + sec.ingest Procedure/Line/settle Mandate/Trigger + unrelated Line."""

    with cx.tx(because="seed advisory vocabulary and capture contracts", accept="never") as vocab:
        vocab.add_definitions(
            ContractInput(
                kind="contract",
                name="sec.row",
                version=1,
                fields={"status": "enum[affected, not_affected]"},
            ),
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="sec.raw_source",
                    shape="http_response",
                    grade="observed",
                    decoding={
                        "format": "json",
                        "limits": {"decoded_bytes": 65536, "depth": 16, "records": 256},
                    },
                    layout={
                        "records": {
                            "items": {
                                "at": "/items/*",
                                "row": "sec.row@1",
                                "key": {"slug": {"at": "slug", "type": "string{max_len: 32}"}},
                                "fields": {"status": {"at": "status"}},
                            }
                        }
                    },
                ),
            ),
        )
        vocab.schema(_SecAdvisory)
    assert vocab.receipt is not None and vocab.receipt.proposal_id is not None
    _approve_and_activate(cx, reviewer_key, vocab.receipt.proposal_id)

    def _build_ingest(name: str, *, logical_source: str) -> ProcedureSequence:
        seq = ProcedureSequence(
            name,
            slots={"read_file": {"capability": "workspace.file@1"}},
            description=f"Ingest from {logical_source}.",
        )
        fetched = seq.call(
            "fetch",
            slot="read_file",
            input={"relative_path": "feeds/current.json", "logical_source": logical_source},
            captures={"capture": "sec.raw_source"},
        )
        rows = seq.extract("rows", capture=fetched["capture"], records="items")
        seq.claims(
            (ClaimTemplateSpec(type="sec.advisory.status", value=item("fields", "status")),),
            for_each=rows["records"],
            subject=ClaimsSubjectSpec(
                kind="sec.advisory",
                key={"slug": item("key", "slug")},
                create="if_absent",
            ),
        )
        return seq

    with cx.tx(because="create target and unrelated automations", accept="never") as setup:
        setup.add_definitions(
            _build_ingest("sec.ingest", logical_source="feed.v1").build(),
            LineInput(
                kind="line",
                name="sec.ingest.line",
                procedure_name="sec.ingest",
                max_authority="settle",
            ),
            ProcedureMandateInput(
                kind="procedure_mandate",
                name="sec.ingest.mandate",
                line_name="sec.ingest.line",
                grants="settle",
                namespace=("claims",),
                expires="P10D",
                scope=(
                    MandateScopeAuthoring.model_validate(
                        {
                            "claim_type": "sec.advisory.status",
                            "changes": {
                                "create": {"basis": ["extracted"]},
                                "revise": {"basis": ["extracted"]},
                            },
                        }
                    ),
                ),
                subject_creation=("sec.advisory",),
            ),
            TriggerInput(
                kind="trigger",
                name="sec.ingest.trigger",
                schedule=CadenceSchedule(interval_seconds=3600),
                line_name="sec.ingest.line",
            ),
            _build_ingest("sec.other", logical_source="other.v1").build(),
            LineInput(
                kind="line",
                name="sec.other.line",
                procedure_name="sec.other",
                max_authority="propose",
            ),
            ProcedureMandateInput(
                kind="procedure_mandate",
                name="sec.other.mandate",
                line_name="sec.other.line",
                grants="propose",
                namespace=("claims", "subjects/sec.advisory"),
                expires="P10D",
            ),
            TriggerInput(
                kind="trigger",
                name="sec.other.trigger",
                schedule=CadenceSchedule(interval_seconds=7200),
                line_name="sec.other.line",
            ),
        )
    assert setup.receipt is not None and setup.receipt.proposal_id is not None
    _approve_and_activate(cx, reviewer_key, setup.receipt.proposal_id)

    en = cx.line("sec.ingest.line").enable()
    assert en.outcome in {"enabled", "already_enabled"}, en


def test_tx_automation_succession_and_scope_preserving_mandate_renewal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Procedure/Line succession and in-place scope-preserving mandate renewal via cx.tx."""

    gen, _client, _instance_id, reviewer_key, cx = _bootstrap_independent_instance(
        tmp_path, monkeypatch
    )
    try:
        _seed_automation_world(cx, reviewer_key)

        old_line_proof = cx._get("Line:sec.ingest.line", "proof", None, None).proof
        assert isinstance(old_line_proof, dict)
        old_line_digest = str(old_line_proof["artifact_digest"])

        seq_v2 = ProcedureSequence(
            "sec.ingest",
            slots={"read_file": {"capability": "workspace.file@1"}},
            description="Ingest from feed.v2.",
        )
        fetched = seq_v2.call(
            "fetch",
            slot="read_file",
            input={"relative_path": "feeds/v2.json", "logical_source": "feed.v2"},
            captures={"capture": "sec.raw_source"},
        )
        rows = seq_v2.extract("rows", capture=fetched["capture"], records="items")
        seq_v2.claims(
            (ClaimTemplateSpec(type="sec.advisory.status", value=item("fields", "status")),),
            for_each=rows["records"],
            subject=ClaimsSubjectSpec(
                kind="sec.advisory",
                key={"slug": item("key", "slug")},
                create="if_absent",
            ),
        )

        # 1. Succeed Procedure + Line + demote Mandate to propose in one atomic tx.
        with cx.tx(
            because="Upgrade sec.ingest to v2 and carry dependent Line.",
            accept="never",
        ) as succ_tx:
            succ_tx.add_definitions(
                seq_v2.build(),
                LineInput(
                    kind="line",
                    name="sec.ingest.line",
                    procedure_name="sec.ingest",
                    max_authority="settle",
                ),
            )
            succ_tx.renew_mandate(
                "sec.ingest.mandate",
                line_name="sec.ingest.line",
                grants="propose",
                expires="P10D",
            )
        assert succ_tx.receipt is not None and succ_tx.receipt.proposal_id is not None
        _approve_and_activate(cx, reviewer_key, succ_tx.receipt.proposal_id)

        line_proof = cx._get("Line:sec.ingest.line", "proof", None, None).proof
        assert isinstance(line_proof, dict)
        new_line_digest = str(line_proof["artifact_digest"])
        assert new_line_digest != old_line_digest
        new_line_spec = LineSpec.model_validate(line_proof["envelope"])
        assert new_line_spec.procedure.target.name == "sec.ingest"

        demoted_proof = cx._get("ProcedureMandate:sec.ingest.mandate", "proof", None, None).proof
        assert isinstance(demoted_proof, dict)
        demoted_mandate = ProcedureMandate.model_validate(demoted_proof["envelope"])
        assert demoted_mandate.grants == "propose"
        assert demoted_mandate.line.artifact_digest == new_line_digest

        # 2. tx.renew_mandate(..., preserve_scope=True, expires="P30D") recovers settled scope
        # from the demoted predecessor, and independent approval policy holds the proposal.
        with cx.tx(
            because="Restore settle mandate for sec.ingest.line v2.",
            accept="if_allowed",
        ) as restore_tx:
            restore_tx.renew_mandate(
                "sec.ingest.mandate",
                line_name="sec.ingest.line",
                preserve_scope=True,
                expires="P30D",
            )
        assert restore_tx.receipt is not None and restore_tx.receipt.proposal_id is not None
        assert restore_tx.receipt.status != "accepted"
        _approve_and_activate(cx, reviewer_key, restore_tx.receipt.proposal_id)

        restored_proof = cx._get("ProcedureMandate:sec.ingest.mandate", "proof", None, None).proof
        assert isinstance(restored_proof, dict)
        restored = ProcedureMandate.model_validate(restored_proof["envelope"])
        assert restored.grants == "settle"
        assert restored.line.artifact_digest == new_line_digest
        assert [s.claim_type.target.name for s in restored.scope] == ["sec.advisory.status"]
        assert restored.subject_creation == ("sec.advisory",)
        assert restored.expires_at - restored.valid_from == timedelta(days=30)

        # 3. Explicit expires= / expires_at= validation (no silent default or both).
        with pytest.raises(PipelineError, match=r"expires=.*expires_at="):
            with cx.tx(because="missing expires") as bad_tx:
                bad_tx.renew_mandate("sec.ingest.mandate")
        with pytest.raises(PipelineError, match=r"not both"):
            with cx.tx(because="both expires") as bad_tx2:
                bad_tx2.renew_mandate(
                    "sec.ingest.mandate",
                    expires="P30D",
                    expires_at=datetime(2028, 1, 1, tzinfo=UTC),
                )

        # 4. Duration-only renewal + fixed UTC expires_at renewal in place.
        with cx.tx(because="Extend mandate to P90D", accept="never") as ext_tx:
            ext_tx.renew_mandate("sec.ingest.mandate", preserve_scope=True, expires="P90D")
        assert ext_tx.receipt is not None and ext_tx.receipt.proposal_id is not None
        _approve_and_activate(cx, reviewer_key, ext_tx.receipt.proposal_id)

        extended_proof = cx._get("ProcedureMandate:sec.ingest.mandate", "proof", None, None).proof
        assert isinstance(extended_proof, dict)
        extended = ProcedureMandate.model_validate(extended_proof["envelope"])
        assert extended.expires_at - extended.valid_from == timedelta(days=90)

        target_expires_at = datetime.now(UTC) + timedelta(days=120)
        with cx.tx(because="Fix expires_at UTC", accept="never") as fixed_tx:
            fixed_tx.renew_mandate(
                "sec.ingest.mandate",
                preserve_scope=True,
                expires_at=target_expires_at,
            )
        assert fixed_tx.receipt is not None and fixed_tx.receipt.proposal_id is not None
        _approve_and_activate(cx, reviewer_key, fixed_tx.receipt.proposal_id)

        fixed_proof = cx._get("ProcedureMandate:sec.ingest.mandate", "proof", None, None).proof
        assert isinstance(fixed_proof, dict)
        fixed_mandate = ProcedureMandate.model_validate(fixed_proof["envelope"])
        assert fixed_mandate.expires_at == target_expires_at
        assert fixed_mandate.lifecycle.predecessor_digest == str(extended_proof["artifact_digest"])
    finally:
        for _ in gen:
            pass
