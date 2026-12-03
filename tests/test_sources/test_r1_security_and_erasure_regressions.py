"""Regression tests for Round 1 review Findings #1-#5, #13-#15 (erasure, laws, security, limits)."""

from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from tests.core_support._support import initialize_local
from tests.core_support._write_support import KIND, caller, cited_captures
from tests.test_sources.test_snapshot_evidence_and_uploads import _seed_family_admitting_world

from cruxible_client.authoring.doc_writes import write_workspace
from cruxible_client.authoring.source_file import (
    SourceFileError,
    read_bounded_snapshot_file,
    resolve_workspace_source_path,
)
from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.authoring.models import (
    SnapshotSelectionObservation,
    SnapshotSelectionSelector,
)
from cruxible_client.contracts.capture_erasure import CaptureEraseRefusedError, CaptureEraseRequest
from cruxible_client.contracts.captures import (
    SNAPSHOT_SOURCE_COORDINATE_TYPE,
    SNAPSHOT_SOURCE_SELECTOR_TYPE,
    CaptureEnvelopeV1,
    CaptureRunCoordinateV1,
    EvidenceCommitment,
    capture_contract_digest,
    capture_contract_path,
    capture_digest,
    render_capture_contract,
    render_capture_envelope,
    snapshot_source_capture_contract,
)
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.documents import (
    DocumentLifecycle,
    DocumentShell,
    document_path,
    render_document,
)
from cruxible_client.contracts.errors import WriteRefusalError
from cruxible_client.contracts.source_references import ExternalSourceReference
from cruxible_client.contracts.sources import (
    RemoteSourceSpec,
    SnapshotSourceSpec,
    WorkspaceSourceSpec,
)
from cruxible_client.contracts.write import (
    SetChange,
    SnapshotEvidence,
    WriteRequest,
    WriteSourceRegistration,
)
from cruxible_core.compiler.compiler import (
    COMPILER_REVISION_73,
    COMPILER_REVISION_74,
    COMPILER_REVISION_75,
)
from cruxible_core.coverage.contracts import CoverageAccessProfile
from cruxible_core.proposals.proposals import AuthenticatedActor, ProposalAdmissionRequest
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
from cruxible_core.service.authoring.write_verbs import service_playbill_write
from cruxible_core.service.discovery.next import NextRequest, service_playbill_next
from cruxible_core.service.evidence.capture_erasure import service_erase_capture
from cruxible_core.storage.capture_metadata import capture_envelope

WI1 = f"{KIND}/wi-1"
WI2 = f"{KIND}/wi-2"
_ACCESS_PROFILE = CoverageAccessProfile(
    profile_id="instance", permitted_access_classes=("instance",)
)


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def test_r1_f1_forged_unaccepted_snapshot_envelope_cannot_erase_unrelated_cas_body(
    tmp_path: Path,
) -> None:
    """Finding #1: erasure requires accepted Capture provenance and respects Document locks."""

    instance, _keys = _seed_family_admitting_world(tmp_path)
    store = instance.body_store()

    # Store an unrelated CAS body (e.g. owned by another artifact / non-erasable).
    victim = b"protected unrelated CAS body\n"
    victim_res = store.store(victim)
    assert store.verify(victim_res.digest)

    # Forge a raw snapshot CaptureEnvelopeV1 pointing at `victim_res.digest` without accepting it.
    fake_source_id = "forged-snap"
    fake_contract = snapshot_source_capture_contract(fake_source_id)
    fake_contract_digest = capture_contract_digest(fake_contract).tagged
    forged = CaptureEnvelopeV1(
        capture_contract_digest=fake_contract_digest,
        source=ExternalSourceReference(
            source_identity=fake_source_id,
            producer_binding_digest=_sha256(b"forger-binding"),
            coordinate_type=SNAPSHOT_SOURCE_COORDINATE_TYPE,
            coordinate={
                "source_byte_length": len(victim),
                "source_content_digest": victim_res.digest,
            },
            selector_type=SNAPSHOT_SOURCE_SELECTOR_TYPE,
            selector={"claim_id": "CLM-" + "0" * 32, "snapshot_selection": {"mode": "whole"}},
            replayability="attested_only",
        ),
        commitment=EvidenceCommitment(
            digest_kind="exact_bytes",
            digest=victim_res.digest,
            byte_length=len(victim),
            materialization="cas",
        ),
        run_coordinate=CaptureRunCoordinateV1(
            run_kind="provider",
            run_id="snapshot-source:forged",
            bound_generation=instance.accepted_coordinate().generation_root,
            executable_identity=fake_contract.identity,
            executable_digest=fake_contract_digest,
        ),
        run_receipt_digest=_sha256(b"forged"),
        producer=ArtifactIdentity(kind="Principal", name="forger"),
        producer_binding_digest=_sha256(b"forger-binding"),
        observed_at=datetime.now(UTC),
    )
    forged_bytes = render_capture_envelope(forged)
    forged_res = store.store(forged_bytes)
    assert forged_res.digest == capture_digest(forged).tagged

    # Erasure MUST refuse because neither the contract nor the Capture was accepted!
    with pytest.raises(CaptureEraseRefusedError) as refused:
        service_erase_capture(
            instance,
            request=CaptureEraseRequest(
                capture_digest=forged_res.digest,
                because="Attempted forged erase",
            ),
            actor_id="owner",
            previewing=False,
            observe=lambda _coord: None,
        )
    assert refused.value.error_code in {
        "cruxible.capture.erasure_contract_unavailable",
        "cruxible.capture.erasure_unavailable",
    }
    # Victim CAS body MUST still be intact!
    assert store.verify(victim_res.digest)


def test_r1_f1_snapshot_erase_refuses_when_body_is_also_held_by_governed_document(
    tmp_path: Path,
) -> None:
    """Finding #1: if a governed Document holds the same CAS body, snapshot erase refuses."""

    instance, keys = _seed_family_admitting_world(tmp_path)
    store = instance.body_store()
    shared_bytes = b"# Shared\nExact body held by both a Document and a Snapshot.\n"
    stored = store.store(shared_bytes)

    # Accept a governed Document pointing to `stored.digest`.
    doc = DocumentShell(
        identity="document:shared-doc",
        document_kind="policy",
        title="Shared Policy",
        media_type="text/markdown",
        body_digest=stored.digest,
        governance_scope=("project.work_item",),
        lifecycle=DocumentLifecycle(revision=1),
    )
    head = instance.accepted_coordinate()
    tree = dict(instance.immutable_tree_at(head.git_oid))
    tree[document_path("shared-doc")] = render_document(doc)
    prop = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="owner"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/add-shared-doc",
            proposed_base_oid=head.git_oid,
        ),
        candidate_tree=tree,
        timestamp="2026-12-02T12:00:00.000000Z",
    )
    assert prop.candidate is not None, prop.evaluation
    receipt = service_activate_playbill_proposal(
        instance,
        proposal_id=prop.admission.proposal_id,
        activated_by="owner",
    )
    assert receipt.status == "accepted"

    # Cite the same bytes as a whole snapshot.
    out = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Cite shared snapshot",
            sources=(
                WriteSourceRegistration(
                    source_id="shared-snap",
                    spec=SnapshotSourceSpec(
                        body_digest=stored.digest,
                        byte_length=len(shared_bytes),
                        label="shared.md",
                    ),
                ),
            ),
            changes=(
                SetChange(
                    subject=WI1,
                    field="title",
                    value="Shared",
                    evidence=SnapshotEvidence(source_id="shared-snap", whole=True),
                ),
            ),
        ),
        caller=caller(),
    )
    assert out.status == "accepted", out
    cap = next(iter(cited_captures(instance, out.changes[0].claim)))

    with pytest.raises(CaptureEraseRefusedError) as refused:
        service_erase_capture(
            instance,
            request=CaptureEraseRequest(capture_digest=cap, because="Erase snapshot"),
            actor_id="owner",
            previewing=False,
            observe=lambda _coord: None,
        )
    assert refused.value.error_code == "cruxible.capture.erasure_prohibited"
    assert store.verify(stored.digest)


def test_r1_f2_erasure_leaves_zero_passage_plaintext_in_envelope_or_next_indexes(
    tmp_path: Path,
) -> None:
    """Finding #2: retained Capture envelope and next facts hold zero anchor/section plaintext."""

    instance, _keys = _seed_family_admitting_world(tmp_path)
    secret_line = "TOP-SECRET-REVIEW-MARKER-9942"
    secret_heading = "ConfidentialHeading8831"
    body = f"# Doc\n\n## {secret_heading}\nLine with {secret_line} inside.\n".encode()
    stored = instance.body_store().store(body)

    out = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Cite secret anchor and section",
            sources=(
                WriteSourceRegistration(
                    source_id="secret-snap",
                    spec=SnapshotSourceSpec(
                        body_digest=stored.digest,
                        byte_length=len(body),
                        label="secret.md",
                    ),
                ),
            ),
            changes=(
                SetChange(
                    subject=WI1,
                    field="title",
                    value="Has anchor",
                    evidence=SnapshotEvidence(
                        source_id="secret-snap", anchor=f"Line with {secret_line} inside."
                    ),
                ),
                SetChange(
                    subject=WI2,
                    field="title",
                    value="Has section",
                    evidence=SnapshotEvidence(
                        source_id="secret-snap", section=("Doc", secret_heading)
                    ),
                ),
            ),
        ),
        caller=caller(),
    )
    assert out.status == "accepted", out
    cap_anchor = next(iter(cited_captures(instance, out.changes[0].claim)))
    cap_section = next(iter(cited_captures(instance, out.changes[1].claim)))

    # Even BEFORE erasure, the retained Capture envelopes hold ZERO plaintext!
    access = BodyAccessContext(principal_id="test", can_read_body=True)
    env_anchor = capture_envelope(instance.body_store(), cap_anchor, access=access)
    env_section = capture_envelope(instance.body_store(), cap_section, access=access)
    assert secret_line not in env_anchor.model_dump_json()
    assert secret_heading not in env_section.model_dump_json()

    # Erase both Captures -> whole + passage bodies erased, zero plaintext anywhere.
    erased = service_erase_capture(
        instance,
        request=CaptureEraseRequest(capture_digest=cap_anchor, because="Purge secret"),
        actor_id="owner",
        previewing=False,
        observe=lambda _coord: None,
    )
    assert erased.status == "erased"
    assert not instance.body_store().verify(stored.digest)
    assert not instance.body_store().verify(env_anchor.commitment.digest)

    # `next` still runs cleanly after erasure and never contains the plaintext.
    queue = service_playbill_next(
        instance,
        request=NextRequest(evaluation_time=datetime.now(UTC), access_profile=_ACCESS_PROFILE),
    )
    assert secret_line not in queue.model_dump_json()
    assert secret_heading not in queue.model_dump_json()


@pytest.mark.parametrize(
    "compiler",
    [COMPILER_REVISION_73, COMPILER_REVISION_74, COMPILER_REVISION_75],
    ids=["rev73", "rev74", "rev75"],
)
def test_r1_f3_older_revisions_refuse_snapshot_source_capture_contract_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compiler: Any
) -> None:
    """Finding #3: ordinary proposals on compiler rev 73/74/75 refuse snapshot_source contracts."""

    with monkeypatch.context() as patch:
        patch.setattr(
            "cruxible_core.runtime.instance.current_compiler_coordinate",
            lambda: compiler,
        )
        instance, _owner = initialize_local(tmp_path)
    assert instance.accepted_coordinate().compiler == compiler
    contract = snapshot_source_capture_contract("older-rev-blocked")
    head = instance.accepted_coordinate()
    tree = dict(instance.immutable_tree_at(head.git_oid))
    tree[capture_contract_path(contract.identity.name)] = render_capture_contract(contract)

    admitted = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="owner"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/snapshot-contract-on-older-rev",
            proposed_base_oid=head.git_oid,
        ),
        candidate_tree=tree,
        timestamp="2026-12-02T12:00:00.000000Z",
    )
    assert admitted.candidate is None
    assert any(
        d.code == "cruxible.source.requires_compiler_upgrade"
        for d in admitted.evaluation.diagnostics
    ), admitted.evaluation.diagnostics


def test_r1_f4_daemon_verifies_client_supplied_snapshot_selector_against_cas_body(
    tmp_path: Path,
) -> None:
    """Finding #4: daemon rejects spoofed binary spans, wrong anchors, or wrong occurrences."""

    instance, _keys = _seed_family_admitting_world(tmp_path)
    # 1. Binary body in CAS with a forged span observation -> MUST refuse!
    pdf_bytes = b"%PDF-1.4\n\x00\xfe\xffhello-world\n%%EOF\n"
    pdf_stored = instance.body_store().store(pdf_bytes)
    fake_span = pdf_bytes[12:23]
    forged_binary_obs = SnapshotSelectionObservation(
        source_id="bin-spoof",
        source_content_digest=pdf_stored.digest,
        source_byte_length=len(pdf_bytes),
        selected_bytes_digest=_sha256(fake_span),
        selector=SnapshotSelectionSelector(
            mode="span",
            anchor="hello-world",
            start_byte=12,
            end_byte=23,
            observed_occurrence_count=1,
        ),
    )
    bin_out = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Spoof binary span",
            sources=(
                WriteSourceRegistration(
                    source_id="bin-spoof",
                    spec=SnapshotSourceSpec(
                        body_digest=pdf_stored.digest,
                        byte_length=len(pdf_bytes),
                        label="bin.pdf",
                    ),
                ),
            ),
            changes=(
                SetChange(
                    subject=WI1,
                    field="title",
                    value="Bad",
                    evidence=SnapshotEvidence(source_id="bin-spoof", observation=forged_binary_obs),
                ),
            ),
        ),
        caller=caller(),
    )
    assert bin_out.status == "refused", bin_out
    assert "binary_selector_unsupported" in bin_out.model_dump_json()

    # 2. UTF-8 body where anchor is repeated ("dup") but client lies observed_occurrence_count=1!
    utf8_bytes = b"dup\nmiddle\ndup\n"
    utf8_stored = instance.body_store().store(utf8_bytes)
    spoof_occ = SnapshotSelectionObservation(
        source_id="dup-spoof",
        source_content_digest=utf8_stored.digest,
        source_byte_length=len(utf8_bytes),
        selected_bytes_digest=_sha256(b"dup"),
        selector=SnapshotSelectionSelector(
            mode="span",
            anchor="dup",
            start_byte=0,
            end_byte=3,
            observed_occurrence_count=1,
        ),
    )
    occ_out = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Spoof occurrence count",
            sources=(
                WriteSourceRegistration(
                    source_id="dup-spoof",
                    spec=SnapshotSourceSpec(
                        body_digest=utf8_stored.digest,
                        byte_length=len(utf8_bytes),
                        label="dup.txt",
                    ),
                ),
            ),
            changes=(
                SetChange(
                    subject=WI1,
                    field="title",
                    value="Bad",
                    evidence=SnapshotEvidence(source_id="dup-spoof", observation=spoof_occ),
                ),
            ),
        ),
        caller=caller(),
    )
    assert occ_out.status == "refused", occ_out
    assert "occurrence_count_mismatch" in occ_out.model_dump_json()


def test_r1_f5_hardened_workspace_path_symlink_and_remote_uri_validation(tmp_path: Path) -> None:
    """Finding #5: nested/cased .git/.cruxible, drives, symlinks, signed URLs & fragments."""

    for bad_path in (
        ".GIT/config",
        ".Cruxible/files.yaml",
        "nested/.git/HEAD",
        "nested/.CRUXIBLE/identity.json",
        "C:docs/spec.md",
        "c:foo",
    ):
        with pytest.raises(ValidationError):
            WorkspaceSourceSpec(path=bad_path)

    for bad_uri in (
        "https://bucket.s3.amazonaws.com/k?X-Amz-Signature=abc&X-Amz-Credential=xyz",
        "https://storage.googleapis.com/b/o?X-Goog-Signature=abc",
        "https://acct.blob.core.windows.net/c/b?sv=2022-11-02&se=2027-01-01&sp=r&sr=b",
        "https://example.com/app#access_token=secret123",
        "https://example.com/app#token=xyz",
        "https://example.com/app#Bearer%20secret",
    ):
        with pytest.raises(ValidationError):
            RemoteSourceSpec(uri=bad_uri)

    # Normal anchor fragment on remote URI stays valid.
    ok_uri = RemoteSourceSpec(uri="https://example.com/docs/spec#section-2")
    assert ok_uri.uri.endswith("#section-2")

    # Symlink inside workspace resolving into .git/config must be refused by resolver.
    ws = tmp_path / "ws"
    (ws / ".git").mkdir(parents=True)
    (ws / ".git" / "config").write_text("[core]\n")
    link = ws / "innocent.md"
    link.symlink_to(ws / ".git" / "config")
    assert resolve_workspace_source_path(ws, root="default", path="innocent.md") is None


def test_r1_f13_refused_binary_selector_writes_zero_bytes_to_cas(tmp_path: Path) -> None:
    """Finding #13: selector validation runs before upload_cas_bytes so refusal writes 0 bytes."""

    pdf = tmp_path / "report.pdf"
    pdf_bytes = b"%PDF-1.4\n\x00\xffbinary-body\n%%EOF\n"
    pdf.write_bytes(pdf_bytes)
    uploaded: list[bytes] = []

    class _RecordingClient:
        def upload_cas_bytes(self, _instance_id: str, data: bytes, **_kw: Any) -> Any:
            uploaded.append(data)
            raise AssertionError("upload_cas_bytes must not run before selector validation")

    with pytest.raises(WriteRefusalError) as refused:
        write_workspace(
            WriteRequest(
                because="Binary anchor must fail before upload",
                changes=(
                    SetChange(
                        subject=WI1,
                        field="title",
                        value="Bad",
                        evidence=SnapshotEvidence(snapshot=f"{pdf}#binary-body"),
                    ),
                ),
            ),
            workspace=tmp_path,
            submit=lambda _req: (_ for _ in ()).throw(AssertionError("must not submit")),
            client=_RecordingClient(),
            instance_id="inst_test",
        )
    assert refused.value.error_code == "cruxible.snapshot.binary_selector_unsupported"
    assert uploaded == []


def test_r1_f14_bounded_local_read_and_inline_body_route_enforces_operator_ceiling(
    playbill_http: tuple[Any, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #14: bounded local read refuses oversized files; /bodies enforces operator limit."""

    big = tmp_path / "big.bin"
    big.write_bytes(b"A" * 2048)
    with pytest.raises(SourceFileError) as too_big:
        read_bounded_snapshot_file(big, max_bytes=1024)
    assert too_big.value.error_code == "cruxible.snapshot.too_large"
    assert len(read_bounded_snapshot_file(big, max_bytes=2048)) == 2048

    # Configure operator upload_max_bytes below inline threshold (1024 bytes) and test /bodies!
    client, instance_id, _key = playbill_http
    operator = get_playbill_manager().provider_runtime_operator()
    small_cfg = operator.config.model_copy(update={"upload_max_bytes": 1024})
    monkeypatch.setattr(operator, "config", small_cfg)

    ok_resp = client.post(
        f"/api/v1/{instance_id}/bodies",
        json={"content_base64": base64.b64encode(b"x" * 1024).decode("ascii")},
    )
    assert ok_resp.status_code == 200, ok_resp.text

    over_resp = client.post(
        f"/api/v1/{instance_id}/bodies",
        json={"content_base64": base64.b64encode(b"x" * 1025).decode("ascii")},
    )
    assert over_resp.status_code == 400, over_resp.text
    assert "1024" in over_resp.text


def test_r1_f15_missing_replacement_bytes_keep_whole_file_drift_and_flag_span_unobserved(
    tmp_path: Path,
) -> None:
    """Finding #15: missing replacement CAS keeps whole-file drift and flags span unobserved."""

    instance, _keys = _seed_family_admitting_world(tmp_path)
    store = instance.body_store()
    v1_bin = b"%PDF-1.4\n\x00v1\n%%EOF\n"
    v2_bin = b"%PDF-1.4\n\x00v2-updated\n%%EOF\n"
    v1_txt = b"# Note\nStable line one.\n"
    v2_txt = b"# Note\nChanged line two.\n"
    d1_bin = store.store(v1_bin).digest
    d2_bin = store.store(v2_bin).digest
    d1_txt = store.store(v1_txt).digest
    d2_txt = store.store(v2_txt).digest

    # Cite v1_bin (whole) and v1_txt (span).
    r1 = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Cite v1 snapshots",
            sources=(
                WriteSourceRegistration(
                    source_id="bin-slot",
                    spec=SnapshotSourceSpec(
                        body_digest=d1_bin, byte_length=len(v1_bin), label="doc.pdf"
                    ),
                ),
                WriteSourceRegistration(
                    source_id="txt-slot",
                    spec=SnapshotSourceSpec(
                        body_digest=d1_txt, byte_length=len(v1_txt), label="note.md"
                    ),
                ),
            ),
            changes=(
                SetChange(
                    subject=WI1,
                    field="title",
                    value="Bin v1",
                    evidence=SnapshotEvidence(source_id="bin-slot", whole=True),
                ),
                SetChange(
                    subject=WI2,
                    field="title",
                    value="Txt v1",
                    evidence=SnapshotEvidence(source_id="txt-slot", anchor="Stable line one."),
                ),
            ),
        ),
        caller=caller(),
    )
    assert r1.status == "accepted", r1
    claim_bin = r1.changes[0].claim
    claim_txt = r1.changes[1].claim

    # Replace both slots to v2.
    r2 = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Replace both slots to v2",
            sources=(
                WriteSourceRegistration(
                    source_id="bin-slot",
                    spec=SnapshotSourceSpec(
                        body_digest=d2_bin, byte_length=len(v2_bin), label="doc.pdf"
                    ),
                    replace=True,
                ),
                WriteSourceRegistration(
                    source_id="txt-slot",
                    spec=SnapshotSourceSpec(
                        body_digest=d2_txt, byte_length=len(v2_txt), label="note.md"
                    ),
                    replace=True,
                ),
            ),
            changes=(),
        ),
        caller=caller(),
    )
    assert r2.status == "accepted", r2

    # Remove v2 bodies from disk (simulating unavailable/damaged replacement CAS bodies).
    store.erase(d2_bin)
    store.erase(d2_txt)

    # Whole-file binary drift STILL fires; span replacement unavailability surfaces unobserved!
    queue = service_playbill_next(
        instance,
        request=NextRequest(evaluation_time=datetime.now(UTC), access_profile=_ACCESS_PROFILE),
    )
    by_claim = {(item.subject_identity, item.reason) for item in queue.items}
    assert (f"Claim:{claim_bin}", "citation_drifted") in by_claim, by_claim
    assert (f"Claim:{claim_txt}", "citation_source_unobserved") in by_claim, by_claim
