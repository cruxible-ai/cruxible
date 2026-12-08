"""Slice 2 tests: 16 MiB chunked CAS uploads, SnapshotEvidence, atomic sources, and erasure."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.core_support._write_support import KIND, SELF_SOURCE, seed_write_surface

from cruxible_client.contracts.capture_erasure import CaptureEraseRequest
from cruxible_client.contracts.captures import (
    SNAPSHOT_SOURCE_COORDINATE_TYPE,
    capture_retained_body_digests,
)
from cruxible_client.contracts.claims import parse_claim
from cruxible_client.contracts.policies import (
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
)
from cruxible_client.contracts.snapshot_selectors import (
    SnapshotSelectionError,
    evaluate_snapshot_selector_drift,
    select_snapshot_observation,
)
from cruxible_client.contracts.sources import (
    SnapshotSourceSpec,
    WorkspaceSourceSpec,
    default_snapshot_source_id,
)
from cruxible_client.contracts.uploads import UPLOAD_PART_SIZE, CaptureUploadCompleteRequest
from cruxible_client.contracts.write import (
    SetRequest,
    SnapshotEvidence,
    WriteRequest,
    WriteSourceRegistration,
    as_write_request,
)
from cruxible_client.errors import CoreError
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.governance.keys import generate_client_principal_key
from cruxible_core.proposals.proposals import AuthenticatedActor
from cruxible_core.runtime.permissions import reset_permissions
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.app import create_app
from cruxible_core.server.credentials import reset_runtime_credential_store
from cruxible_core.server.registry import get_registry, reset_registry
from cruxible_core.service.authoring.write_verbs import WriteCaller, service_playbill_write
from cruxible_core.service.evidence.capture_erasure import service_erase_capture
from cruxible_core.storage.capture_metadata import capture_envelope
from cruxible_core.storage.cas import BodyAccessContext

_ACCESS = BodyAccessContext(principal_id="owner", can_read_body=True)


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _seed_family_admitting_world(tmp_path: Path):
    """Seed a write surface whose `title` ClaimType admits the `workspace_file` family."""

    from cruxible_client.contracts.claim_types import (
        claim_type_digest,
        claim_type_path,
        parse_claim_type,
        render_claim_type,
    )
    from cruxible_core.proposals.proposals import ProposalAdmissionRequest
    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal

    instance, keys = seed_write_surface(tmp_path, self_approval=True)
    head = instance.accepted_coordinate()
    tree = dict(instance.immutable_tree_at(head.git_oid))
    ct_path = claim_type_path(f"{KIND}.title")
    current_ct = parse_claim_type(tree[ct_path], path=ct_path)
    updated_ct = current_ct.model_copy(
        update={
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(
                rules=(
                    ClaimEvidenceAdmissionRule(
                        rule_id="source",
                        claim_roles=("observation",),
                        capture_contracts=(SELF_SOURCE.identity.name,),
                        capture_contract_families=("workspace_file",),
                        admission="direct",
                        subject_binding="exact_claim_subject",
                    ),
                )
            ),
            "lifecycle": current_ct.lifecycle.model_copy(
                update={"predecessor_digest": claim_type_digest(current_ct).tagged}
            ),
        }
    )
    tree[ct_path] = render_claim_type(updated_ct)
    proposal = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="owner"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/admit-workspace-file-family",
            proposed_base_oid=head.git_oid,
        ),
        candidate_tree=tree,
        timestamp="2026-12-02T12:00:00.000000Z",
    )
    assert proposal.candidate is not None, proposal.evaluation
    receipt = service_activate_playbill_proposal(
        instance,
        proposal_id=proposal.admission.proposal_id,
        activated_by="owner",
    )
    assert receipt.status == "accepted"
    return instance, keys


def test_snapshot_selector_modes_binary_refusal_and_drift_eval() -> None:
    md = (
        b"# Ruling\n\n"
        b"Policy alpha governs releases.\n\n"
        b"## Exceptions\n\n"
        b"Emergency hotfix allowed.\n"
    )
    obs_anchor = select_snapshot_observation(
        md, source_id="ruling-1", anchor="Policy alpha governs releases."
    )
    assert obs_anchor.selector.mode == "span"
    assert obs_anchor.selector.anchor == "Policy alpha governs releases."

    obs_lines = select_snapshot_observation(md, source_id="ruling-1", lines=(3, 3))
    assert obs_lines.selector.mode == "span"
    assert obs_lines.selected_bytes_digest == obs_anchor.selected_bytes_digest

    obs_section = select_snapshot_observation(
        md, source_id="ruling-1", section=("Ruling", "Exceptions")
    )
    assert obs_section.selector.mode == "span"
    assert obs_section.selector.section is not None
    assert obs_section.selector.section.path == ("Ruling", "Exceptions")

    # Drift checks on replacement content:
    # Unrelated edit keeps anchor intact
    md_unrelated = md + b"\n## Appendix\n\nExtra text.\n"
    assert (
        evaluate_snapshot_selector_drift(
            md_unrelated,
            selector=obs_anchor.selector.model_dump(mode="json"),
            committed_digest=obs_anchor.selected_bytes_digest,
        )
        == "intact"
    )
    # Duplicating anchor makes it ambiguous
    md_dup = md + b"\nPolicy alpha governs releases.\n"
    assert (
        evaluate_snapshot_selector_drift(
            md_dup,
            selector=obs_anchor.selector.model_dump(mode="json"),
            committed_digest=obs_anchor.selected_bytes_digest,
        )
        == "ambiguous"
    )
    # Removing anchor marks it gone
    md_gone = md.replace(b"Policy alpha governs releases.", b"Policy beta governs releases.")
    assert (
        evaluate_snapshot_selector_drift(
            md_gone,
            selector=obs_anchor.selector.model_dump(mode="json"),
            committed_digest=obs_anchor.selected_bytes_digest,
        )
        == "gone"
    )

    # Binary PDF supports whole=True and refuses passage selectors
    pdf = b"%PDF-1.7\n\x00\xff\xfe binary payload"
    obs_whole = select_snapshot_observation(pdf, source_id="spec-pdf", whole=True)
    assert obs_whole.selector.mode == "whole"
    assert obs_whole.selected_bytes_digest == _sha256(pdf)
    assert (
        evaluate_snapshot_selector_drift(
            pdf + b"!",
            selector=obs_whole.selector.model_dump(mode="json"),
            committed_digest=obs_whole.selected_bytes_digest,
        )
        == "changed"
    )
    with pytest.raises(SnapshotSelectionError) as exc_info:
        select_snapshot_observation(pdf, source_id="spec-pdf", anchor="PDF")
    assert exc_info.value.code == "cruxible.snapshot.binary_selector_unsupported"


def test_chunked_cas_upload_works_without_upload_root_and_sources_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "server-state"
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state))
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()
    try:
        registered = get_registry().create_governed_instance_with_id("inst_snap_uploads")
        instance_id = registered.record.instance_id
        managed = Path(registered.record.location)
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
        with TestClient(create_app()) as http:
            initialized = http.post(
                f"/api/v1/{instance_id}/init",
                json={
                    "principals": [
                        owner.principal.model_dump(mode="json"),
                        reviewer.principal.model_dump(mode="json"),
                    ]
                },
            )
            assert initialized.status_code == 200, initialized.text
            transport = CruxibleClient(base_url="http://cruxible")
            transport._client = http  # type: ignore[assignment]

            # Procedure upload still refuses when upload_root is not configured
            with pytest.raises(CoreError) as proc_refused:
                transport.open_capture_upload(
                    instance_id, byte_length=4, sha256=_sha256(b"test"), filename="x.txt"
                )
            assert (
                getattr(proc_refused.value, "error_code", None) == "cruxible.upload.not_configured"
            )

            # Small body (<= 512 KiB) uploads inline in one round-trip
            small = b"small external evidence\n"
            small_res = transport.upload_cas_bytes(instance_id, small, filename="note.txt")
            assert small_res.digest == _sha256(small)
            assert small_res.byte_length == len(small)

            # Large binary (> 512 KiB -> 3 parts, stays under 1 MB edge cap per part)
            large = b"%PDF-1.7\n\x00" + (b"ABCD1234" * 160_000)
            assert len(large) > 2 * UPLOAD_PART_SIZE
            large_res = transport.upload_cas_bytes(
                instance_id, large, filename="/var/spool/Audit Report #1.pdf"
            )
            assert large_res.digest == _sha256(large)
            assert large_res.byte_length == len(large)

            # Verify CAS-targeted session cannot be completed via Procedure /complete
            cas_sess = transport.open_capture_upload(
                instance_id,
                byte_length=4,
                sha256=_sha256(b"abcd"),
                filename="a.bin",
                target="cas",
            )
            transport.put_capture_upload_part(instance_id, cas_sess.upload_id, 0, b"abcd")
            with pytest.raises(CoreError) as wrong_complete:
                transport.complete_capture_upload(
                    instance_id,
                    cas_sess.upload_id,
                    CaptureUploadCompleteRequest(procedure="demo"),
                )
            assert getattr(wrong_complete.value, "error_code", None) in {
                "cruxible.upload.not_configured",
                "cruxible.upload.not_found",
            }
            # Completing on /complete-cas succeeds and cleans up the staging session
            cas_done = transport.complete_capture_upload_cas(instance_id, cas_sess.upload_id)
            assert cas_done.digest == _sha256(b"abcd")
            assert (
                not get_playbill_manager()
                .body_upload_store(instance_id)
                .has_session(cas_sess.upload_id)
            )

            # GET /sources returns empty list initially
            empty = transport.list_sources(instance_id)
            assert empty.items == ()
            assert empty.next_cursor is None
    finally:
        get_playbill_manager().clear()
        reset_runtime_credential_store()
        reset_registry()
        reset_permissions()


def test_atomic_snapshot_write_reuse_workspace_autoreg_and_erasure(tmp_path: Path) -> None:
    instance, _keys = _seed_family_admitting_world(tmp_path)
    caller = WriteCaller(
        actor=AuthenticatedActor(actor_id="owner"), may_activate=True, may_approve=True
    )

    # 1. One-step atomic snapshot registration + UTF-8 anchor citation in ONE generation
    ruling_bytes = b"# Ruling\n\nPolicy X applies to release 0.7.\n\n## Detail\n\nMust verify.\n"
    stored_ruling = instance.body_store().store(ruling_bytes)
    snap_id = default_snapshot_source_id("/var/spool/ruling.md", body_digest=stored_ruling.digest)
    obs = select_snapshot_observation(
        ruling_bytes, source_id=snap_id, anchor="Policy X applies to release 0.7."
    )
    before_head = instance.accepted_coordinate().git_oid
    outcome = service_playbill_write(
        instance,
        request=as_write_request(
            SetRequest(
                subject=f"{KIND}/wi-1",
                field="title",
                value="Follow Policy X",
                because="Ruling snapshot mandates Policy X.",
                evidence=SnapshotEvidence(source_id=snap_id, observation=obs),
                sources=(
                    WriteSourceRegistration(
                        source_id=snap_id,
                        spec=SnapshotSourceSpec(
                            body_digest=stored_ruling.digest,
                            byte_length=len(ruling_bytes),
                            label="ruling.md",
                        ),
                        media_type="text/markdown",
                    ),
                ),
            )
        ),
        caller=caller,
    )
    assert outcome.status == "accepted", outcome
    assert outcome.changes[0].verdict == "supported"
    claim_id = outcome.changes[0].claim
    assert claim_id is not None
    # Single atomic generation moved head exactly once
    history = instance.accepted_history()
    assert history[-2].oid == before_head

    # 2. A ClaimType listing only one specific foreign contract marks snapshot uncovered
    uncovered_measured = service_playbill_write(
        instance,
        request=as_write_request(
            SetRequest(
                subject=f"{KIND}/wi-1",
                field="measured",
                value=42,
                because="Attempt snapshot quote on repo.reports-only field.",
                evidence=SnapshotEvidence(source_id=snap_id, observation=obs),
            )
        ),
        caller=caller,
    )
    assert uncovered_measured.status == "accepted"
    assert uncovered_measured.changes[0].verdict == "uncovered"

    # 3. Two-step reuse over pure daemon/MCP (observation=None, citing registered source_id!)
    pdf_bytes = b"%PDF-1.7\n\x00\x01\x02signed audit pdf bytes"
    stored_pdf = instance.body_store().store(pdf_bytes)
    reg_only = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Register signed audit PDF snapshot.",
            sources=(
                WriteSourceRegistration(
                    source_id="audit-pdf",
                    spec=SnapshotSourceSpec(
                        body_digest=stored_pdf.digest,
                        byte_length=len(pdf_bytes),
                        label="audit.pdf",
                    ),
                    media_type="application/pdf",
                ),
            ),
        ),
        caller=caller,
    )
    assert reg_only.status == "accepted", reg_only

    # Cite registered binary snapshot with whole=True and observation=None (daemon resolves!)
    cite_pdf = service_playbill_write(
        instance,
        request=as_write_request(
            SetRequest(
                subject=f"{KIND}/wi-2",
                field="title",
                value="Audit signed",
                because="Signed audit PDF confirms signoff.",
                evidence=SnapshotEvidence(source_id="audit-pdf", whole=True),
            )
        ),
        caller=caller,
    )
    assert cite_pdf.status == "accepted", cite_pdf
    assert cite_pdf.changes[0].verdict == "supported"

    # Cite registered UTF-8 snapshot with section selector and observation=None
    cite_sec = service_playbill_write(
        instance,
        request=as_write_request(
            SetRequest(
                subject=f"{KIND}/wi-3",
                field="title",
                value="Verify detail",
                because="Detail section requires verification.",
                evidence=SnapshotEvidence(source_id=snap_id, section=("Ruling", "Detail")),
            )
        ),
        caller=caller,
    )
    assert cite_sec.status == "accepted", cite_sec
    assert cite_sec.changes[0].verdict == "supported"

    # 4. Atomic workspace source auto-registration + idempotent re-use + conflict refusal
    ws_reg = WriteSourceRegistration(
        source_id="doc-docs-spec.md",
        spec=WorkspaceSourceSpec(root="default", path="docs/spec.md"),
        media_type="text/markdown",
    )
    ws_first = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Register workspace doc-docs-spec.md.",
            sources=(ws_reg,),
        ),
        caller=caller,
    )
    assert ws_first.status == "accepted"
    ws_idem = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Idempotent workspace registration.",
            sources=(ws_reg,),
        ),
        caller=caller,
    )
    assert ws_idem.status == "unchanged"
    ws_conflict = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Conflicting workspace remap without replace.",
            sources=(
                WriteSourceRegistration(
                    source_id="doc-docs-spec.md",
                    spec=WorkspaceSourceSpec(root="default", path="docs/other.md"),
                ),
            ),
        ),
        caller=caller,
    )
    assert ws_conflict.status == "refused"
    assert ws_conflict.refusal is not None
    assert ws_conflict.refusal.code == "cruxible.source.conflict"

    # 5. Erasure destroys BOTH committed span body AND full snapshot CAS body!
    from cruxible_core.service.claims.claim_refs import resolve_claim_ref

    head = instance.accepted_coordinate()
    resolved_claim = resolve_claim_ref(instance, head, claim_id)
    claim_raw = instance.blob_at(head.git_oid, resolved_claim.path)
    assert claim_raw is not None
    claim_art = parse_claim(claim_raw, path=resolved_claim.path)
    span_cap_digest = claim_art.backing.citations[0].capture_digest
    span_env = capture_envelope(instance.body_store(), span_cap_digest, access=_ACCESS)
    assert span_env.source.coordinate_type == SNAPSHOT_SOURCE_COORDINATE_TYPE  # type: ignore[union-attr]
    retained = capture_retained_body_digests(span_env)
    assert span_env.commitment.digest in retained
    assert stored_ruling.digest in retained
    assert len(retained) == 2

    erase_res = service_erase_capture(
        instance,
        request=CaptureEraseRequest(
            capture_digest=span_cap_digest,
            because="Customer requested snapshot PII erasure.",
        ),
        actor_id="owner",
        previewing=False,
        observe=lambda _coord: None,
    )
    assert erase_res.status == "erased"
    assert set(erase_res.erasure.body_digests) == {span_env.commitment.digest, stored_ruling.digest}
    assert not instance.body_store().verify(span_env.commitment.digest)
    assert not instance.body_store().verify(stored_ruling.digest)
