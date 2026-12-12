"""Focused regression tests for direct workspace source admission."""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

import pytest

from cruxible_client.contracts.authoring.inputs import CaptureContractInput, SourceInput
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.captures import (
    CaptureFormatError,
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
from cruxible_core.errors import RequestRefusedError
from cruxible_core.service.discovery.get import service_playbill_get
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
OBS_CONTRACT = "test.workspace_admit_obs"


def _workspace_source_world(tmp_path: Path, *, max_bytes: int = 4096):
    instance, root = runbook_world(tmp_path)
    author(
        instance,
        CaptureContractInput(
            kind="capture_contract",
            capture_contract=CaptureContractInputRecord(
                name=OBS_CONTRACT,
                shape="http_response",
                grade="observed",
                max_bytes=max_bytes,
            ),
        ),
        name="cc-ws-obs",
    )
    author(
        instance,
        SourceInput(
            kind="source",
            source_id="ws-doc",
            spec=WorkspaceSourceSpec(path="data/doc.json"),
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
    result = service_admit_source_capture(
        instance,
        "ws-doc",
        SourceCaptureAdmissionRequest(
            capture_contract=OBS_CONTRACT,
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
    contract, contract_digest = _resolve_capture_contract(instance, OBS_CONTRACT, coordinate=coord)
    assert result.capture_contract_digest == contract_digest

    raw_env = bodies.read(result.capture_digest, access=FULL_ACCESS)
    envelope = parse_capture_envelope(raw_env)
    assert capture_digest(envelope).tagged == result.capture_digest
    assert envelope.commitment.digest == bodies.digest_bytes(payload).tagged
    assert envelope.commitment.byte_length == len(payload)
    assert envelope.source.coordinate["workspace_path"] == "data/doc.json"
    assert envelope.source.coordinate["source_id"] == "ws-doc"

    # Verify via Capture verification contract (exact digest & commitment checks).
    verified_env = verify_capture(
        result.capture_digest,
        store=PositionedBodies(bodies),
        contract=contract,
        require_production_proof=False,
    )
    assert verified_env.commitment.digest == envelope.commitment.digest

    # Verify via governed source-bridge reader.
    bridge_env = _read_verified_source_capture(
        instance,
        cap_digest=result.capture_digest,
        effective_max_bytes=4096,
        actor_context=actor(),
        can_read_restricted=True,
        source_id="ws-doc",
    )
    assert bridge_env.commitment.digest == envelope.commitment.digest

    # Verify Capture card resolves the newly admitted workspace Capture.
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

    # Existing digest verification remains intact: a wrong digest or tampered body fails closed.
    wrong_digest = "sha256:" + "0" * 64
    with pytest.raises((CasError, CaptureFormatError)):
        verify_capture(
            wrong_digest,
            store=bodies,
            contract=contract,
            require_production_proof=False,
        )

    body_hex = envelope.commitment.digest.removeprefix("sha256:")
    body_path = instance.root / "cas" / "sha256" / body_hex[:2] / body_hex
    body_path.chmod(0o600)
    body_path.write_bytes(b"corrupted-workspace-bytes")
    with pytest.raises((CasError, CaptureFormatError)):
        verify_capture(
            result.capture_digest,
            store=bodies,
            contract=contract,
            require_production_proof=False,
        )


def test_workspace_source_admission_typed_refusals_for_missing_denied_symlink_and_over_budget(
    tmp_path: Path,
) -> None:
    instance, root, ws_reader = _workspace_source_world(tmp_path, max_bytes=32)
    doc = root / "data" / "doc.json"

    # 1. Missing file -> typed RequestRefusedError (never CanonicalEncodingError).
    if doc.exists():
        doc.unlink()
    with pytest.raises(RequestRefusedError) as missing_exc:
        service_admit_source_capture(
            instance,
            "ws-doc",
            SourceCaptureAdmissionRequest(capture_contract=OBS_CONTRACT),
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
                    SourceCaptureAdmissionRequest(capture_contract=OBS_CONTRACT),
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

    # 3. Symlink -> typed RequestRefusedError (symlink).
    target = root / "data" / "real.json"
    target.write_bytes(b'{"ok":true}')
    doc.unlink()
    doc.symlink_to(target)
    try:
        with pytest.raises(RequestRefusedError) as symlink_exc:
            service_admit_source_capture(
                instance,
                "ws-doc",
                SourceCaptureAdmissionRequest(capture_contract=OBS_CONTRACT),
                actor_context=actor(),
                evaluation_time=NOW + timedelta(minutes=5),
                workspace_file_reader=ws_reader,
                can_read_restricted=True,
            )
        assert symlink_exc.value.error_code == "cruxible.source.workspace_read_refused"
        assert "symlink" in str(symlink_exc.value)
    finally:
        doc.unlink()

    # 4. Over contract max_bytes -> typed cruxible.source.over_budget.
    doc.write_bytes(b"x" * 64)
    with pytest.raises(RequestRefusedError) as budget_exc:
        service_admit_source_capture(
            instance,
            "ws-doc",
            SourceCaptureAdmissionRequest(capture_contract=OBS_CONTRACT),
            actor_context=actor(),
            evaluation_time=NOW + timedelta(minutes=6),
            workspace_file_reader=ws_reader,
            can_read_restricted=True,
        )
    assert budget_exc.value.error_code == "cruxible.source.over_budget"

    # 5. Missing workspace reader -> typed cruxible.source.workspace_unavailable.
    with pytest.raises(RequestRefusedError) as no_reader_exc:
        service_admit_source_capture(
            instance,
            "ws-doc",
            SourceCaptureAdmissionRequest(capture_contract=OBS_CONTRACT),
            actor_context=actor(),
            evaluation_time=NOW + timedelta(minutes=7),
            workspace_file_reader=None,
            can_read_restricted=True,
        )
    assert no_reader_exc.value.error_code == "cruxible.source.workspace_unavailable"
