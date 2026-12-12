"""Real-route C14 disclosure parity tests for orient(section='sources') vs Capture reads."""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, CruxibleClient
from cruxible_client.contracts.authoring.inputs import SourceInput, lower_authoring_input
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.sources import RemoteSourceSpec
from cruxible_core.runtime.permissions import reset_permissions
from cruxible_core.service.discovery import sources as sources_mod

OPEN_CONTRACT = "test.open_summary_obs"
RESTRICTED_CONTRACT = "test.restricted_summary_obs"
OPEN_PAYLOAD = b"open-source-summary-payload"
RESTRICTED_PAYLOAD = b"restricted-secret-summary-payload-42-bytes"


def _seed_open_and_restricted_sources(
    http: TestClient, instance_id: str, tmp_path: Path
) -> tuple[str, str]:
    client = CruxibleClient(base_url="http://cruxible")
    client._client = http  # type: ignore[assignment]  # noqa: SLF001
    cx = Cruxible._from_client(  # noqa: SLF001
        client,
        instance_id=instance_id,
        workspace=tmp_path,
        clock=lambda: datetime.now(UTC),
    )
    cs = cx.change_set(rationale="Seed open and restricted CaptureContracts and Sources.")
    cs.capture_contract(
        CaptureContractInputRecord(
            name=OPEN_CONTRACT,
            shape="http_response",
            grade="observed",
            max_bytes=4096,
            body_access="open",
        )
    )
    cs.capture_contract(
        CaptureContractInputRecord(
            name=RESTRICTED_CONTRACT,
            shape="http_response",
            grade="observed",
            max_bytes=4096,
            body_access="restricted",
            erasable=True,
        )
    )
    cs._member(  # noqa: SLF001
        lower_authoring_input(
            SourceInput(
                kind="source",
                source_id="src-open",
                spec=RemoteSourceSpec(uri="https://feeds.example.com/open.json"),
            )
        ),
        {"kind": "source", "source_id": "src-open"},
    )
    cs._member(  # noqa: SLF001
        lower_authoring_input(
            SourceInput(
                kind="source",
                source_id="src-restricted",
                spec=RemoteSourceSpec(uri="https://feeds.example.com/restricted.json"),
            )
        ),
        {"kind": "source", "source_id": "src-restricted"},
    )
    submitted = cs.submit(accept="if_allowed")
    assert submitted.outcome is not None and submitted.outcome.status == "landed", submitted

    adm_open = http.post(
        f"/api/v1/{instance_id}/sources/src-open/admit-capture",
        json={
            "capture_contract": OPEN_CONTRACT,
            "content_base64": base64.b64encode(OPEN_PAYLOAD).decode("ascii"),
        },
    )
    assert adm_open.status_code == 200, adm_open.text
    adm_restricted = http.post(
        f"/api/v1/{instance_id}/sources/src-restricted/admit-capture",
        json={
            "capture_contract": RESTRICTED_CONTRACT,
            "content_base64": base64.b64encode(RESTRICTED_PAYLOAD).decode("ascii"),
        },
    )
    assert adm_restricted.status_code == 200, adm_restricted.text
    return str(adm_open.json()["capture_digest"]), str(adm_restricted.json()["capture_digest"])


def _sources_by_name(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["logical_source"]: row for row in payload["sources"]}


def test_source_summary_matches_c14_disclosure_across_real_http_routes(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http, instance_id, _key = playbill_http
    open_digest, restricted_digest = _seed_open_and_restricted_sources(http, instance_id, tmp_path)

    # --- Equivalent READ_ONLY caller (no cruxible_body_read_restricted) ---
    monkeypatch.setenv("CRUXIBLE_MODE", "read_only")
    reset_permissions()
    try:
        opened_envelopes: list[str] = []
        orig_capture_envelope = sources_mod.capture_envelope

        def _spy_capture_envelope(store: Any, digest: str, *, access: Any) -> Any:
            opened_envelopes.append(digest)
            return orig_capture_envelope(store, digest, access=access)

        monkeypatch.setattr(sources_mod, "capture_envelope", _spy_capture_envelope)

        orient_ro = http.get(f"/api/v1/{instance_id}/orient", params={"section": "sources"})
        assert orient_ro.status_code == 200, orient_ro.text
        orient_ro_json = orient_ro.json()
        rows_ro = _sources_by_name(orient_ro_json)

        # C14 invariant: restricted Capture envelope is NEVER read for a READ_ONLY caller.
        assert opened_envelopes == [open_digest]
        assert RESTRICTED_PAYLOAD.decode("ascii") not in orient_ro.text
        assert OPEN_PAYLOAD.decode("ascii") not in orient_ro.text

        # Open source shows envelope metadata as expected.
        open_latest = rows_ro["src-open"]["latest"]
        assert open_latest["ref"] == f"Capture:{open_digest}"
        assert open_latest["observed_at"] is not None
        assert open_latest["size"] == len(OPEN_PAYLOAD)
        assert open_latest["status"] == "available"

        # Restricted source withholds envelope-derived fields (observed_at, size,
        # status_detail, erased) while preserving landing metadata & existence.
        restricted_latest = rows_ro["src-restricted"]["latest"]
        assert restricted_latest["ref"] == f"Capture:{restricted_digest}"
        assert restricted_latest["capture"].startswith("CAP-")
        assert restricted_latest["landed_at"] is not None
        assert restricted_latest["status"] == "available"
        assert "observed_at" not in restricted_latest
        assert "size" not in restricted_latest
        assert "status_detail" not in restricted_latest
        assert "erased" not in restricted_latest

        # Compare against GET /get?ref=Capture:<restricted_digest> for the SAME READ_ONLY caller.
        card_ro = http.post(
            f"/api/v1/{instance_id}/get",
            json={"ref": f"Capture:{restricted_digest}"},
        )
        assert card_ro.status_code == 200, card_ro.text
        card_ro_body = card_ro.json()["card"]
        assert card_ro_body["access"] == "restricted"
        assert card_ro_body["status"] == "available"
        assert card_ro_body["withheld"] is not None
        assert "observed_at" not in card_ro_body
        assert "size" not in card_ro_body
        assert "status_detail" not in card_ro_body
        assert "erased" not in card_ro_body

        # Compare against POST /captures/read for the SAME READ_ONLY caller.
        read_ro = http.post(
            f"/api/v1/{instance_id}/captures/read",
            json={"capture_digest": restricted_digest},
        )
        assert read_ro.status_code == 200, read_ro.text
        read_ro_body = read_ro.json()
        assert read_ro_body["status"] == "restricted"
        assert read_ro_body["reason"] == "body_restricted"
        assert read_ro_body.get("envelope") is None
        assert read_ro_body.get("material") is None
    finally:
        monkeypatch.delenv("CRUXIBLE_MODE")
        reset_permissions()

    # --- Equivalent GOVERNED_WRITE caller (holds cruxible_body_read_restricted) ---
    monkeypatch.setenv("CRUXIBLE_MODE", "governed_write")
    reset_permissions()
    try:
        orient_gw = http.get(f"/api/v1/{instance_id}/orient", params={"section": "sources"})
        assert orient_gw.status_code == 200, orient_gw.text
        rows_gw = _sources_by_name(orient_gw.json())
        restricted_gw = rows_gw["src-restricted"]["latest"]
        assert restricted_gw["ref"] == f"Capture:{restricted_digest}"
        assert restricted_gw["observed_at"] is not None
        assert restricted_gw["size"] == len(RESTRICTED_PAYLOAD)
        assert restricted_gw["status"] == "available"
        assert RESTRICTED_PAYLOAD.decode("ascii") not in orient_gw.text

        card_gw = http.post(
            f"/api/v1/{instance_id}/get",
            json={"ref": f"Capture:{restricted_digest}"},
        )
        assert card_gw.status_code == 200, card_gw.text
        card_gw_body = card_gw.json()["card"]
        assert card_gw_body["source"] == "src-restricted"
        assert card_gw_body["observed_at"] is not None
        assert "withheld" not in card_gw_body
    finally:
        monkeypatch.delenv("CRUXIBLE_MODE")
        reset_permissions()


def test_erased_restricted_capture_matches_c14_visibility_across_tiers(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http, instance_id, _key = playbill_http
    _open_digest, restricted_digest = _seed_open_and_restricted_sources(http, instance_id, tmp_path)

    # Erase the restricted Capture body (preview then commit under default admin mode).
    preview = http.post(
        f"/api/v1/{instance_id}/captures/erase",
        json={
            "capture_digest": restricted_digest,
            "because": "Rotated secret payload.",
            "dry_run": True,
        },
    )
    assert preview.status_code == 200, preview.text
    committed = http.post(
        f"/api/v1/{instance_id}/captures/erase",
        json={
            "capture_digest": restricted_digest,
            "because": "Rotated secret payload.",
            "dry_run": False,
            "at": preview.json()["coordinate"]["digest"],
        },
    )
    assert committed.status_code == 200, committed.text

    # READ_ONLY caller sees neither erasure metadata nor status_detail (matching capture_card).
    monkeypatch.setenv("CRUXIBLE_MODE", "read_only")
    reset_permissions()
    try:
        orient_ro = http.get(f"/api/v1/{instance_id}/orient", params={"section": "sources"})
        assert orient_ro.status_code == 200, orient_ro.text
        latest_ro = _sources_by_name(orient_ro.json())["src-restricted"]["latest"]
        assert "erased" not in latest_ro
        assert "status_detail" not in latest_ro
        assert "observed_at" not in latest_ro
        assert "size" not in latest_ro

        card_ro = http.post(
            f"/api/v1/{instance_id}/get",
            json={"ref": f"Capture:{restricted_digest}"},
        )
        assert card_ro.status_code == 200, card_ro.text
        assert "erased" not in card_ro.json()["card"]
        assert "status_detail" not in card_ro.json()["card"]
        assert latest_ro["status"] == card_ro.json()["card"]["status"]
    finally:
        monkeypatch.delenv("CRUXIBLE_MODE")
        reset_permissions()

    # GOVERNED_WRITE caller sees erased status, status_detail, and erasure record on both routes.
    monkeypatch.setenv("CRUXIBLE_MODE", "governed_write")
    reset_permissions()
    try:
        orient_gw = http.get(f"/api/v1/{instance_id}/orient", params={"section": "sources"})
        assert orient_gw.status_code == 200, orient_gw.text
        latest_gw = _sources_by_name(orient_gw.json())["src-restricted"]["latest"]
        assert latest_gw["status"] == "unavailable"
        assert "erased" in latest_gw["status_detail"]
        assert latest_gw["erased"]["because"] == "Rotated secret payload."

        card_gw = http.post(
            f"/api/v1/{instance_id}/get",
            json={"ref": f"Capture:{restricted_digest}"},
        )
        assert card_gw.status_code == 200, card_gw.text
        card_gw_body = card_gw.json()["card"]
        assert card_gw_body["status"] == "unavailable"
        assert card_gw_body["erased"]["because"] == "Rotated secret payload."
    finally:
        monkeypatch.delenv("CRUXIBLE_MODE")
        reset_permissions()
