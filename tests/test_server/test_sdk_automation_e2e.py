"""Cut-line acceptance test: 80/20 Python Automation SDK using only top-level cruxible_client."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cruxible_client import (
    CaptureContractInputRecord,
    CaptureDecoding,
    CaptureDecodingLimits,
    CaptureLandingByNameSchedule,
    CaptureLayout,
    ClaimsSubjectSpec,
    ClaimTemplateSpec,
    ContractFieldInput,
    Cruxible,
    CruxibleClient,
    ExtractField,
    FileEvidence,
    LayoutRecordSet,
    LineAcquisitionRule,
    LineFindings,
    LocalEd25519ApprovalSigner,
    LocalEd25519ClaimAttestationSigner,
    ProcedureLimits,
    ProcedureMandateInput,
    ProcedureSequence,
    WorldNote,
    item_ref,
)


def _land(
    cx: Cruxible,
    intent,
    reviewer_signer: LocalEd25519ApprovalSigner,
) -> None:
    """Approve and activate a submitted intent when independent review is required."""
    outcome = intent.outcome
    if outcome is not None and outcome.status == "landed":
        cx.refresh()
        return
    proposal = intent.proposal
    assert proposal is not None, (intent, intent.diagnostics)
    reviewed = proposal.review()
    proposal.approve(signer=reviewer_signer, reviewed=reviewed)
    cx.refresh()


def test_end_to_end_python_automation_from_top_level_cruxible_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise the 0.7.0 80/20 Python automation cut end-to-end with top-level imports only.

    1. Create a Subject and linked Note in one ``w.write(...)``;
    2. Define Contracts and a pure Capability via ``cx.change_set().contract(...).capability(...)``;
    3. Author a CaptureContract, Procedure (``ProcedureSequence``), Line, scoped Mandate,
       and Trigger;
    4. Run the resulting automation and verify ``cx.attest`` and ``cx.rebind`` plus
       discoverability in ``Cruxible`` / ``World`` / ``world.pyi``.
    """
    from cruxible_core.governance.keys import generate_client_principal_key
    from cruxible_core.runtime.permissions import reset_permissions
    from cruxible_core.runtime.playbill_manager import get_playbill_manager
    from cruxible_core.server.app import create_app
    from cruxible_core.server.credentials import reset_runtime_credential_store
    from cruxible_core.server.registry import get_registry, reset_registry

    state = tmp_path / "server-state"
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state))
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()

    registered = get_registry().create_governed_instance_with_id("inst_sdk_auto_e2e")
    instance_id = registered.record.instance_id
    managed = Path(registered.record.location)

    workspace = tmp_path / "workspace"
    (workspace / "data").mkdir(parents=True)
    (workspace / "docs").mkdir(parents=True)
    (workspace / "data" / "advisories.json").write_text(
        json.dumps(
            {
                "items": [
                    {"slug": "adv-001", "severity": "high"},
                    {"slug": "adv-002", "severity": "medium"},
                ]
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (workspace / "docs" / "triage.md").write_text(
        "# Triage\n\n## Initial\nTracked from intake.\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    get_registry().attach_governed_workspace(instance_id, workspace)

    owner = generate_client_principal_key(
        tmp_path / "owner-custody",
        principal_id="operator",
        kind="ordinary",
        forbidden_roots=(managed,),
    )
    reviewer = generate_client_principal_key(
        tmp_path / "reviewer-custody",
        principal_id="reviewer",
        kind="ordinary",
        forbidden_roots=(managed,),
    )
    reviewer_signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=reviewer.private_key_path,
        expected_public_key=reviewer.principal.public_key,
        forbidden_roots=(managed, workspace),
    )
    attest_signer = LocalEd25519ClaimAttestationSigner.open(
        signer="operator",
        signing_key_id=owner.principal.public_key_digest,
        private_key_path=owner.private_key_path,
        expected_public_key=owner.principal.public_key,
        forbidden_roots=(managed, workspace),
    )

    try:
        with TestClient(create_app()) as http:
            initialized = http.post(
                f"/api/v1/{instance_id}/init",
                json={
                    "principals": [
                        owner.principal.model_dump(mode="json"),
                        reviewer.principal.model_dump(mode="json"),
                    ],
                },
            )
            assert initialized.status_code == 200, initialized.text

            transport = CruxibleClient(base_url="http://cruxible")
            transport._client = http  # type: ignore[assignment]
            cx = Cruxible._from_client(transport, instance_id=instance_id, workspace=workspace)

            # Scope cut guard: no runbook or provider packager builder on ChangeSetDraft.
            draft_check = cx.change_set()
            assert not hasattr(draft_check, "runbook")
            assert not hasattr(draft_check, "publish")
            assert not hasattr(draft_check, "package")

            # Step 0: Seed vocabulary (SubjectKind + slug & triage_note fields) via cx.change_set().
            vocab = cx.change_set(rationale="Define sec.advisory vocabulary.")
            vocab.field(
                "sec.advisory",
                "slug",
                "string{min_len: 1, max_len: 64}",
                description="Advisory identifier.",
                key=True,
            )
            vocab.field(
                "sec.advisory",
                "triage_note",
                "string{min_len: 1, max_len: 200}",
                description="Normative triage summary.",
            )
            vocab.subject_kind(name="sec.advisory", description="Tracked security advisory.")
            _land(cx, vocab.submit(), reviewer_signer)

            # Step 1: Create a Subject and linked Note in one atomic w.write(...).
            w = cx.world()
            adv = w.sec.advisory.define("adv-001").set(
                triage_note="Tracked from intake.",
                evidence=FileEvidence(file="docs/triage.md#Initial"),
            )
            note = w.note(
                "docs/notes.md",
                heading="ADV-001 Context",
                text="Created alongside the advisory Subject.",
                about=[adv],
            )
            assert isinstance(note, WorldNote)
            written = w.write(adv, note, because="Create advisory and linked note together.")
            assert written.status == "accepted", written
            assert adv.address == "sec.advisory/adv-001"
            triage_claim = written.changes[1].claim
            assert triage_claim is not None
            assert written.changes[2].about == ("sec.advisory/adv-001",)
            cx.refresh()
            assert any(link.relation == "about" for link in cx.backlinks(adv.address).links)

            # Step 2: Define Contracts and a pure Capability via cx.change_set().
            contract_intent = (
                cx.change_set(rationale="Define advisory row and pure scoring capability.")
                .contract(
                    "sec.advisory-row",
                    version=1,
                    description="One extracted advisory row.",
                    fields={
                        "severity": ContractFieldInput(
                            type="enum[low, medium, high]",
                            description="Observed advisory severity.",
                        ),
                    },
                )
                .contract(
                    "sec.score-request",
                    version=1,
                    description="Scoring input.",
                    fields={"severity": "enum[low, medium, high]"},
                )
                .contract(
                    "sec.score-result",
                    version=1,
                    description="Scoring output.",
                    fields={"score": "int{0..100}"},
                )
                .capability(
                    "sec.score-severity",
                    version=1,
                    description="Return a numeric risk score for a severity.",
                    effect="pure",
                    in_="sec.score-request@1",
                    out="sec.score-result@1",
                )
                .submit()
            )
            _land(cx, contract_intent, reviewer_signer)
            assert cx.get("Contract:sec.advisory-row@1").value is not None
            assert cx.get("Capability:sec.score-severity@1").value is not None

            # Step 3: Author CaptureContract, ProcedureSequence, Line, scoped Mandate, and Trigger.
            capture_contract = CaptureContractInputRecord(
                name="sec.advisory-doc",
                shape="foreign_span",
                decoding=CaptureDecoding(
                    format="json",
                    limits=CaptureDecodingLimits(decoded_bytes=65536, depth=16, records=100),
                ),
                layout=CaptureLayout(
                    records={
                        "advisories": LayoutRecordSet(
                            at="/items/*",
                            key={
                                "slug": ExtractField(at="slug", type="key_part<sec.advisory:slug>")
                            },
                            row="sec.advisory-row@1",
                            fields={
                                "severity": ExtractField(at="severity"),
                            },
                        )
                    }
                ),
            )
            seq = ProcedureSequence(
                "ingest-advisories",
                description="Read workspace advisories.json and settle severity Claims.",
                slots={"read": {"capability": {"name": "workspace.file", "version": 1}}},
                hard_caps=ProcedureLimits(provider_calls=4, items=16),
            )
            raw = seq.call(
                "read_file",
                slot="read",
                input={
                    "logical_source": "sec.advisory-feed",
                    "relative_path": "data/advisories.json",
                },
                captures={"capture": "sec.advisory-doc"},
            )
            rows = seq.extract("rows", capture=raw["capture"], records="advisories")
            seq.claims(
                (
                    ClaimTemplateSpec(
                        type="sec.advisory.severity",
                        value=item_ref("fields", "severity"),
                        role="observation",
                        rationale="Severity extracted from advisories.json.",
                    ),
                ),
                for_each=rows["records"],
                subject=ClaimsSubjectSpec(
                    kind="sec.advisory",
                    key={"slug": item_ref("key", "slug")},
                    create="if_absent",
                ),
            )
            mandate = ProcedureMandateInput(
                kind="procedure_mandate",
                name="advisory-ingest-settle",
                line_name="advisory-ingest",
                grants="settle",
                expires="30d",
                scope="observations",
                subject_creation=("sec.advisory",),
            )
            automation = cx.change_set(rationale="Author advisory ingestion automation.")
            automation.capture_contract(capture_contract)
            automation.field(
                "sec.advisory",
                "severity",
                "enum[low, medium, high]",
                description="Observed severity.",
                default_role="observation",
                evidence=["sec.advisory-doc"],
            )
            automation_intent = (
                automation.procedure(definition=seq)
                .line(
                    name="advisory-ingest",
                    procedure="ingest-advisories",
                    findings=LineFindings(),
                    acquisition={
                        "read_file.capture": LineAcquisitionRule.model_validate(
                            {"max_age": "PT1H"}
                        ).model_dump(mode="json")
                    },
                    max_authority="settle",
                )
                .procedure_mandate(mandate)
                .trigger(
                    name="advisory-on-landing",
                    line="advisory-ingest",
                    schedule=CaptureLandingByNameSchedule(capture_contract="sec.advisory-doc"),
                )
                .submit()
            )
            _land(cx, automation_intent, reviewer_signer)

            # Step 4: Run the resulting automation and exercise cx.attest & cx.rebind.
            run = cx.line("advisory-ingest").run()
            assert run.status == "succeeded", json.dumps(
                cx.get(f"ProcedureRun:{run.run_id}", detail="proof").value,
                indent=2,
                default=str,
            )
            assert run.terminal_egress and run.terminal_egress[0].settle_outcome == "settled"
            cx.refresh()

            w_after = cx.world()
            adv1_sev = w_after.sec.advisory["adv-001"].severity
            adv2_sev = w_after.sec.advisory["adv-002"].severity
            assert len(adv1_sev) == 1 and adv1_sev[0].value == "high"
            assert len(adv2_sev) == 1 and adv2_sev[0].value == "medium"

            # Attest the settled Claim via cx.attest(...).
            attested = cx.attest(
                adv1_sev[0].claim_id,
                stance="support",
                signer=attest_signer,
                because="Verified severity against advisory feed.",
            )
            assert attested.event_digest
            assert attested.statement_digest

            # Update cited doc and rebind the drifted Claim via cx.rebind(...).
            (workspace / "docs" / "triage.md").write_text(
                "# Triage\n\n## Updated\nTracked from intake and confirmed.\n",
                encoding="utf-8",
            )
            rebound = cx.rebind(
                triage_claim,
                file="docs/triage.md#Updated",
                because="Rebind onto updated triage heading.",
            )
            assert rebound.status == "accepted", rebound

            # Verify discoverability across Cruxible, World.describe(), and world.pyi header.
            described = w_after.describe()
            stub_header = w_after.stub().split("\nfrom ", 1)[0]
            cx_doc = Cruxible.__doc__ or ""
            for marker in ("cx.world()", "cx.change_set", "cx.attest", "cx.rebind"):
                assert marker in cx_doc, f"{marker} missing from Cruxible.__doc__"
            for marker in ("cx.change_set", "cx.attest", "cx.rebind"):
                assert marker in described, f"{marker} missing from World.describe()"
                assert marker in stub_header, f"{marker} missing from world.pyi header"
    finally:
        get_playbill_manager().clear()
        reset_runtime_credential_store()
        reset_registry()
        reset_permissions()
