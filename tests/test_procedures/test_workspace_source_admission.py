"""Focused regression tests for direct workspace source admission."""

from __future__ import annotations

import base64
import os
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.authoring.inputs import CaptureContractInput, SourceInput
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.capture_reads import CaptureReadRequest
from cruxible_client.contracts.captures import (
    CaptureEnvelope,
    CaptureFormatError,
    CaptureProductionUnproven,
    SourceAdmissionCaptureEvidence,
    capture_digest,
    parse_capture_envelope,
    verify_capture,
)
from cruxible_client.contracts.errors import CanonicalEncodingError, CasError
from cruxible_client.contracts.get_reads import GetRequest
from cruxible_client.contracts.sources import (
    SourceCaptureAdmissionRequest,
    WorkspaceSourceSpec,
)
from cruxible_core.documents.workspace_file import WorkspaceFileReader, workspace_binding_digest
from cruxible_core.errors import RequestRefusedError
from cruxible_core.service.discovery.get import service_playbill_get
from cruxible_core.service.evidence.capture_reads import (
    CaptureReadInvalid,
    service_read_playbill_capture,
    verify_accepted_capture,
)
from cruxible_core.service.procedures.source_inputs import (
    _read_verified_source_capture,
    _resolve_capture_contract,
    service_admit_source_capture,
)
from cruxible_core.storage.cas import BodyAccessContext
from cruxible_core.storage.read_positions import PositionedBodies
from tests.support.operation_world import NOW, actor
from tests.support.runbooks import author, readers, runbook_world

FULL_ACCESS = BodyAccessContext(
    principal_id="ws-admit-test",
    can_read_body=True,
    can_read_restricted=True,
)
FOREIGN_CONTRACT = "test.workspace_admit_foreign"
HTTP_CONTRACT = "test.workspace_admit_http"


def _workspace_source_world(
    tmp_path: Path,
    *,
    max_bytes: int = 4096,
    source_path: str = "data/doc.json",
) -> tuple[Any, Path, WorkspaceFileReader]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    instance, root = runbook_world(tmp_path)
    author(
        instance,
        CaptureContractInput(
            kind="capture_contract",
            capture_contract=CaptureContractInputRecord(
                name=FOREIGN_CONTRACT,
                shape="foreign_span",
                grade="observed",
                max_bytes=max_bytes,
            ),
        ),
        name="cc-ws-foreign",
    )
    author(
        instance,
        CaptureContractInput(
            kind="capture_contract",
            capture_contract=CaptureContractInputRecord(
                name=HTTP_CONTRACT,
                shape="http_response",
                grade="observed",
                max_bytes=max_bytes,
            ),
        ),
        name="cc-ws-http",
    )
    author(
        instance,
        SourceInput(
            kind="source",
            source_id="ws-doc",
            spec=WorkspaceSourceSpec(path=source_path),
        ),
        name="src-ws-doc",
    )
    return instance, root, readers(instance, root)["workspace_file_reader"]


def test_workspace_source_admission_produces_verifiable_capture_and_preserves_digest_checks(
    tmp_path: Path,
) -> None:
    instance, root, ws_reader = _workspace_source_world(tmp_path)
    doc = root / "data" / "doc.json"
    payload = b'{"items": [{"slug": "ADV-1", "status": "affected"}]}\n'
    doc.write_bytes(payload)

    eval_time = NOW + timedelta(minutes=2)
    # 1. Self-asserted foreign_span contract verifies across ALL public surfaces
    #    including uncited verify_accepted_capture (with production proof enabled)
    #    and service_read_playbill_capture.
    result = service_admit_source_capture(
        instance,
        "ws-doc",
        SourceCaptureAdmissionRequest(
            capture_contract=FOREIGN_CONTRACT,
            logical_source="commerce.production.orders",
        ),
        actor_context=actor(),
        evaluation_time=eval_time,
        workspace_file_reader=ws_reader,
        can_read_restricted=True,
    )

    assert result.source_id == "ws-doc"
    assert result.source_class == "workspace"
    assert result.logical_source == "commerce.production.orders"
    assert result.byte_length == len(payload)
    assert result.observed_at == eval_time

    bodies = instance.body_store()
    coord = instance.accepted_coordinate()
    foreign_contract, foreign_digest = _resolve_capture_contract(
        instance, FOREIGN_CONTRACT, coordinate=coord
    )
    assert result.capture_contract_digest == foreign_digest

    raw_env = bodies.read(result.capture_digest, access=FULL_ACCESS)
    envelope = parse_capture_envelope(raw_env)
    assert isinstance(envelope, CaptureEnvelope)
    assert envelope.tag == "playbill-capture-envelope-v2"
    assert isinstance(envelope.production_evidence, SourceAdmissionCaptureEvidence)
    assert capture_digest(envelope).tagged == result.capture_digest
    assert envelope.commitment.digest == bodies.digest_bytes(payload).tagged
    assert envelope.commitment.byte_length == len(payload)
    expected_binding = workspace_binding_digest(
        instance_id=instance.descriptor.instance_id,
        canonical_root=root.resolve(),
    )
    assert envelope.source.coordinate["workspace_path"] == "data/doc.json"
    assert envelope.source.coordinate["relative_path"] == "data/doc.json"
    assert envelope.source.coordinate["workspace_binding_digest"] == expected_binding
    assert envelope.source.coordinate["source_id"] == "ws-doc"

    # Full uncited verification (require_production_proof=True) and Capture read succeed.
    accepted = verify_accepted_capture(instance, coord, result.capture_digest, access=FULL_ACCESS)
    assert not isinstance(accepted, str), accepted
    read_res = service_read_playbill_capture(
        instance,
        request=CaptureReadRequest(capture_digest=result.capture_digest),
        access=FULL_ACCESS,
    )
    assert read_res.status == "verified", read_res
    assert read_res.material is not None and read_res.material.body_access is not None
    assert base64.b64decode(read_res.material.body_access.body_base64) == payload

    # Empty (0-byte) workspace file also admits and verifies cleanly under foreign_span.
    doc.write_bytes(b"")
    empty_res = service_admit_source_capture(
        instance,
        "ws-doc",
        SourceCaptureAdmissionRequest(
            capture_contract=FOREIGN_CONTRACT,
            logical_source="commerce.production.orders",
        ),
        actor_context=actor(),
        evaluation_time=eval_time + timedelta(seconds=1),
        workspace_file_reader=ws_reader,
        can_read_restricted=True,
    )
    assert empty_res.byte_length == 0
    empty_read = service_read_playbill_capture(
        instance,
        request=CaptureReadRequest(capture_digest=empty_res.capture_digest),
        access=FULL_ACCESS,
    )
    assert empty_read.status == "verified", empty_read
    assert empty_read.material is not None and empty_read.material.body_access is not None
    assert base64.b64decode(empty_read.material.body_access.body_base64) == b""

    # 2. Daemon-fetched http_response contract admits a v2 source-admission Capture
    #    consumable by the governed source bridge while preserving CaptureProductionUnproven
    #    on uncited public Capture verification/reads.
    doc.write_bytes(payload)
    http_res = service_admit_source_capture(
        instance,
        "ws-doc",
        SourceCaptureAdmissionRequest(
            capture_contract=HTTP_CONTRACT,
            logical_source="commerce.production.orders",
        ),
        actor_context=actor(),
        evaluation_time=eval_time + timedelta(seconds=2),
        workspace_file_reader=ws_reader,
        can_read_restricted=True,
    )
    bridge_env = _read_verified_source_capture(
        instance,
        cap_digest=http_res.capture_digest,
        effective_max_bytes=4096,
        actor_context=actor(),
        can_read_restricted=True,
        source_id="ws-doc",
    )
    assert isinstance(bridge_env, CaptureEnvelope)
    assert bridge_env.commitment.digest == envelope.commitment.digest
    with pytest.raises(CaptureReadInvalid) as unproven_exc:
        verify_accepted_capture(instance, coord, http_res.capture_digest, access=FULL_ACCESS)
    assert isinstance(unproven_exc.value.__cause__, CaptureProductionUnproven)
    assert unproven_exc.value.__cause__.reason == "no_production_record"

    # Verify Capture card resolves the admitted workspace Capture.
    card = service_playbill_get(
        instance,
        request=GetRequest(
            ref=f"Capture:{result.capture_digest}",
            detail="summary",
            evaluation_time=eval_time,
        ),
        access=FULL_ACCESS,
    ).card
    assert card is not None
    assert card.status == "available"  # type: ignore[union-attr]
    assert card.source == "commerce.production.orders"  # type: ignore[union-attr]

    # Existing digest verification remains intact: wrong digest or tampered body fails closed.
    wrong_digest = "sha256:" + "0" * 64
    with pytest.raises((CasError, CaptureFormatError)):
        verify_capture(
            wrong_digest,
            store=PositionedBodies(bodies),
            contract=foreign_contract,
            require_production_proof=True,
        )

    body_hex = envelope.commitment.digest.removeprefix("sha256:")
    body_path = instance.root / "cas" / "sha256" / body_hex[:2] / body_hex
    body_path.chmod(0o600)
    body_path.write_bytes(b"corrupted-workspace-bytes")
    with pytest.raises((CasError, CaptureFormatError)):
        verify_capture(
            result.capture_digest,
            store=bodies,
            contract=foreign_contract,
            require_production_proof=True,
        )


def test_workspace_source_admission_preserves_resolved_root_and_real_filename(
    tmp_path: Path,
) -> None:
    # Register a Source with uppercase spelling to verify real on-disk path preservation
    # on case-folding filesystems as well as two distinct authorized workspace roots.
    instance, root_a, _default_reader = _workspace_source_world(
        tmp_path / "two-roots", source_path="data/DOC.JSON"
    )
    root_b = (tmp_path / "secondary").resolve()
    (root_b / "data").mkdir(parents=True)
    # Write lowercase on-disk file in root_b; on case-sensitive filesystems also create DOC.JSON.
    lower_b = root_b / "data" / "doc.json"
    lower_b.write_bytes(b'{"root":"b"}\n')
    case_folding = (root_b / "data" / "DOC.JSON").exists()
    if not case_folding:
        (root_b / "data" / "DOC.JSON").write_bytes(b'{"root":"b"}\n')
    expected_real_path = "data/doc.json" if case_folding else "data/DOC.JSON"

    multi_reader = WorkspaceFileReader(
        instance_id=instance.descriptor.instance_id,
        operating_profile="local",
        attached_roots=(root_a, root_b),
        managed_roots=(instance.root,),
    )

    admitted = service_admit_source_capture(
        instance,
        "ws-doc",
        SourceCaptureAdmissionRequest(
            capture_contract=FOREIGN_CONTRACT,
            workspace="secondary",
        ),
        actor_context=actor(),
        evaluation_time=NOW + timedelta(minutes=2),
        workspace_file_reader=multi_reader,
        can_read_restricted=True,
    )
    env = parse_capture_envelope(
        instance.body_store().read(admitted.capture_digest, access=FULL_ACCESS)
    )
    coord = env.source.coordinate
    assert coord["workspace_root"] == "default"
    assert coord["workspace_path"] == "data/DOC.JSON"
    assert coord["workspace"] == "secondary"
    assert coord["workspace_binding_digest"] == workspace_binding_digest(
        instance_id=instance.descriptor.instance_id,
        canonical_root=root_b,
    )
    assert coord["relative_path"] == expected_real_path


def test_workspace_source_admission_typed_refusals_for_missing_denied_symlink_and_invalid_selector(
    tmp_path: Path,
) -> None:
    instance, root, ws_reader = _workspace_source_world(tmp_path, max_bytes=32)
    doc = root / "data" / "doc.json"

    # 1. Missing file -> typed RequestRefusedError (never CanonicalEncodingError).
    doc.unlink(missing_ok=True)
    with pytest.raises(RequestRefusedError) as missing_exc:
        service_admit_source_capture(
            instance,
            "ws-doc",
            SourceCaptureAdmissionRequest(capture_contract=FOREIGN_CONTRACT),
            actor_context=actor(),
            evaluation_time=NOW + timedelta(minutes=3),
            workspace_file_reader=ws_reader,
            can_read_restricted=True,
        )
    assert not isinstance(missing_exc.value, CanonicalEncodingError)
    assert missing_exc.value.error_code == "cruxible.source.workspace_read_refused"
    assert "missing" in str(missing_exc.value)

    # 2. Permission-denied file -> typed RequestRefusedError (unreadable).
    if os.geteuid() != 0:
        doc.write_bytes(b'{"ok":true}')
        doc.chmod(0)
        try:
            with pytest.raises(RequestRefusedError) as denied_exc:
                service_admit_source_capture(
                    instance,
                    "ws-doc",
                    SourceCaptureAdmissionRequest(capture_contract=FOREIGN_CONTRACT),
                    actor_context=actor(),
                    evaluation_time=NOW + timedelta(minutes=4),
                    workspace_file_reader=ws_reader,
                    can_read_restricted=True,
                )
        finally:
            doc.chmod(0o600)
        assert not isinstance(denied_exc.value, CanonicalEncodingError)
        assert denied_exc.value.error_code == "cruxible.source.workspace_read_refused"
        assert "unreadable" in str(denied_exc.value)

    # 3. Symlink -> typed RequestRefusedError (symlink), safe whether running as root or non-root.
    target = root / "data" / "real.json"
    target.write_bytes(b'{"ok":true}')
    doc.unlink(missing_ok=True)
    doc.symlink_to(target)
    try:
        with pytest.raises(RequestRefusedError) as symlink_exc:
            service_admit_source_capture(
                instance,
                "ws-doc",
                SourceCaptureAdmissionRequest(capture_contract=FOREIGN_CONTRACT),
                actor_context=actor(),
                evaluation_time=NOW + timedelta(minutes=5),
                workspace_file_reader=ws_reader,
                can_read_restricted=True,
            )
        assert symlink_exc.value.error_code == "cruxible.source.workspace_read_refused"
        assert "symlink" in str(symlink_exc.value)
    finally:
        doc.unlink(missing_ok=True)

    # 4. Over contract max_bytes -> typed cruxible.source.over_budget.
    doc.write_bytes(b"x" * 64)
    with pytest.raises(RequestRefusedError) as budget_exc:
        service_admit_source_capture(
            instance,
            "ws-doc",
            SourceCaptureAdmissionRequest(capture_contract=FOREIGN_CONTRACT),
            actor_context=actor(),
            evaluation_time=NOW + timedelta(minutes=6),
            workspace_file_reader=ws_reader,
            can_read_restricted=True,
        )
    assert budget_exc.value.error_code == "cruxible.source.over_budget"

    # 5. Malformed workspace selector (e.g. "a/b") -> typed RequestRefusedError (never HTTP 500).
    with pytest.raises(RequestRefusedError) as selector_exc:
        service_admit_source_capture(
            instance,
            "ws-doc",
            SourceCaptureAdmissionRequest(
                capture_contract=FOREIGN_CONTRACT,
                workspace="a/b",
            ),
            actor_context=actor(),
            evaluation_time=NOW + timedelta(minutes=7),
            workspace_file_reader=ws_reader,
            can_read_restricted=True,
        )
    assert selector_exc.value.error_code == "cruxible.source.invalid_workspace"

    # 6. Missing workspace reader -> typed cruxible.source.workspace_unavailable.
    with pytest.raises(RequestRefusedError) as no_reader_exc:
        service_admit_source_capture(
            instance,
            "ws-doc",
            SourceCaptureAdmissionRequest(capture_contract=FOREIGN_CONTRACT),
            actor_context=actor(),
            evaluation_time=NOW + timedelta(minutes=8),
            workspace_file_reader=None,
            can_read_restricted=True,
        )
    assert no_reader_exc.value.error_code == "cruxible.source.workspace_unavailable"


def test_direct_capture_admission_routes_source_evidence_through_governed_source_checks(
    tmp_path: Path,
) -> None:
    """Direct Capture inputs carrying SourceAdmissionCaptureEvidence must go through the
    governed-source branch: unrecorded foreign_span inputs refuse, while recorded
    http_response source admissions succeed."""

    from cruxible_client.contracts.captures import capture_components
    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_core.service.procedures.source_inputs import (
        TriggerCaptureRefused,
        _admit_one_direct_capture,
        _build_source_capture_envelope,
        _resolve_live_source,
    )

    instance, root, ws_reader = _workspace_source_world(tmp_path)
    doc = root / "data" / "doc.json"
    payload = b'{"items": [{"slug": "ADV-2", "status": "affected"}]}\n'
    doc.write_bytes(payload)

    eval_time = NOW + timedelta(minutes=3)
    coord = instance.accepted_coordinate()
    public_coord = AcceptedCoordinate.from_internal(coord)
    foreign_contract, foreign_digest = _resolve_capture_contract(
        instance, FOREIGN_CONTRACT, coordinate=coord
    )
    source, src_digest = _resolve_live_source(instance, "ws-doc", coordinate=coord)
    body_digest = instance.body_store().store(payload).digest
    components = capture_components(foreign_contract)
    coord_type = components.coordinate_schema_pins[0].target.name
    sel_type = components.selector_schema_pins[0].target.name
    replayability = (
        "exact"
        if getattr(foreign_contract, "replay", "attested_only") == "exact"
        else "attested_only"
    )

    # 1. Unrecorded v2 foreign_span SourceAdmissionCaptureEvidence in CAS must refuse
    #    because no admitted Source journal record exists.
    _unrecorded_env, unrecorded_digest = _build_source_capture_envelope(
        instance,
        source=source,
        src_digest=src_digest,
        contract=foreign_contract,
        contract_digest=foreign_digest,
        logical_source="commerce.production.orders",
        body_digest=body_digest,
        byte_length=len(payload),
        observed_at=eval_time,
        coordinate=public_coord,
        actor_id=actor().actor_id,
        coord_type=coord_type,
        sel_type=sel_type,
        replayability=replayability,
    )
    with pytest.raises(TriggerCaptureRefused) as unrecorded_exc:
        _admit_one_direct_capture(
            instance,
            input_name="orders",
            field_name="capture",
            digest=unrecorded_digest,
            kind=FOREIGN_CONTRACT,
            coordinate=coord,
            public_coordinate=public_coord,
            contracts={},
            evaluation_time=eval_time,
            max_bytes=4096,
            actor_context=actor(),
            can_read_restricted=True,
        )
    assert unrecorded_exc.value.refusal_code == "trigger_capture_forbidden"
    assert "no admitted Source record" in str(unrecorded_exc.value)

    # 2. Recorded uncited http_response SourceAdmissionCaptureEvidence succeeds on direct
    #    capture admission while still failing uncited public verify_accepted_capture.
    http_res = service_admit_source_capture(
        instance,
        "ws-doc",
        SourceCaptureAdmissionRequest(
            capture_contract=HTTP_CONTRACT,
            logical_source="commerce.production.orders",
        ),
        actor_context=actor(),
        evaluation_time=eval_time + timedelta(seconds=1),
        workspace_file_reader=ws_reader,
        can_read_restricted=True,
    )
    contracts_out: dict[str, Any] = {}
    bound = _admit_one_direct_capture(
        instance,
        input_name="orders",
        field_name="capture",
        digest=http_res.capture_digest,
        kind=HTTP_CONTRACT,
        coordinate=coord,
        public_coordinate=public_coord,
        contracts=contracts_out,
        evaluation_time=eval_time + timedelta(seconds=2),
        max_bytes=4096,
        actor_context=actor(),
        can_read_restricted=True,
    )
    assert bound.input.capture_digest == http_res.capture_digest
    assert isinstance(bound.material.envelope, CaptureEnvelope)
    assert isinstance(bound.material.envelope.production_evidence, SourceAdmissionCaptureEvidence)
    assert http_res.capture_contract_digest in contracts_out


def test_source_admission_capture_forged_receipt_digest_refused(tmp_path: Path) -> None:
    """Replacing producer_receipt_digest and source_admission_receipt_digest with a forged
    matching digest must fail parse and verification even under a self-asserted contract,
    while valid non-self-asserted source captures keep CaptureProductionUnproven."""

    import json

    from cruxible_client.contracts.canonical import canonical_bytes

    instance, root, ws_reader = _workspace_source_world(tmp_path)
    doc = root / "data" / "doc.json"
    doc.write_bytes(b'{"items": []}\n')

    eval_time = NOW + timedelta(minutes=4)
    foreign_res = service_admit_source_capture(
        instance,
        "ws-doc",
        SourceCaptureAdmissionRequest(
            capture_contract=FOREIGN_CONTRACT,
            logical_source="commerce.production.orders",
        ),
        actor_context=actor(),
        evaluation_time=eval_time,
        workspace_file_reader=ws_reader,
        can_read_restricted=True,
    )
    http_res = service_admit_source_capture(
        instance,
        "ws-doc",
        SourceCaptureAdmissionRequest(
            capture_contract=HTTP_CONTRACT,
            logical_source="commerce.production.orders",
        ),
        actor_context=actor(),
        evaluation_time=eval_time + timedelta(seconds=1),
        workspace_file_reader=ws_reader,
        can_read_restricted=True,
    )
    bodies = instance.body_store()
    coord = instance.accepted_coordinate()
    foreign_contract, _ = _resolve_capture_contract(instance, FOREIGN_CONTRACT, coordinate=coord)
    http_contract, _ = _resolve_capture_contract(instance, HTTP_CONTRACT, coordinate=coord)

    # Forge both digests with an arbitrary matching sha256 and recanonicalize.
    raw_obj = json.loads(bodies.read(foreign_res.capture_digest, access=FULL_ACCESS))
    forged_receipt = "sha256:" + "9" * 64
    raw_obj["producer_receipt_digest"] = forged_receipt
    raw_obj["production_evidence"]["source_admission_receipt_digest"] = forged_receipt
    forged_bytes = canonical_bytes(raw_obj)
    forged_digest = bodies.store(forged_bytes).digest

    with pytest.raises(CaptureFormatError):
        parse_capture_envelope(forged_bytes)
    with pytest.raises(CaptureFormatError):
        verify_capture(
            forged_digest,
            store=bodies,
            contract=foreign_contract,
            require_production_proof=True,
        )
    with pytest.raises(CaptureFormatError):
        verify_capture(
            forged_digest,
            store=bodies,
            contract=foreign_contract,
            require_production_proof=False,
        )

    # Valid non-self-asserted source capture preserves CaptureProductionUnproven under
    # require_production_proof=True and passes historical replay (require_production_proof=False).
    with pytest.raises(CaptureProductionUnproven) as unproven:
        verify_capture(
            http_res.capture_digest,
            store=bodies,
            contract=http_contract,
            require_production_proof=True,
        )
    assert unproven.value.reason == "no_production_record"
    verified_replay = verify_capture(
        http_res.capture_digest,
        store=bodies,
        contract=http_contract,
        require_production_proof=False,
    )
    assert isinstance(verified_replay, CaptureEnvelope)
