"""Real-route C14 disclosure parity tests for orient(section='sources') vs Capture reads."""

from __future__ import annotations

import base64
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, CruxibleClient, Field, Subject
from cruxible_client.contracts.authoring.inputs import CaptureContractInput, SourceInput
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.captures import parse_capture_envelope
from cruxible_client.contracts.sources import RemoteSourceSpec
from cruxible_core.runtime.permissions import reset_permissions
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.storage.cas import BodyAccessContext, ContentAddressedBodyStore

OPEN_CONTRACT = "test.open_summary_obs"
RESTRICTED_CONTRACT = "test.restricted_summary_obs"
RESTRICTED_FOREIGN_CONTRACT = "test.restricted_cited_obs"
OPEN_PAYLOAD = b"open-source-summary-payload"
RESTRICTED_PAYLOAD = b"restricted-secret-summary-payload-42-bytes"


class _SecItem(Subject):
    """Item citing a restricted Capture."""

    kind: ClassVar[str] = "sec.item"
    slug: Annotated[str, Field(key=True, min_len=1, max_len=64)]
    status: Annotated[
        Literal["open", "closed"],
        Field(role="observation", contracts=(RESTRICTED_FOREIGN_CONTRACT,)),
    ]


def _seed_open_and_restricted_sources(
    http: TestClient, instance_id: str, tmp_path: Path
) -> tuple[str, str, str]:
    client = CruxibleClient(base_url="http://cruxible")
    client._client = http  # type: ignore[assignment]  # noqa: SLF001
    cx = Cruxible._from_client(  # noqa: SLF001
        client,
        instance_id=instance_id,
        workspace=tmp_path,
        clock=lambda: datetime.now(UTC),
    )
    with cx.tx(because="Seed open and restricted CaptureContracts and Sources.") as seed_tx:
        seed_tx.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name=OPEN_CONTRACT,
                    shape="http_response",
                    grade="observed",
                    max_bytes=4096,
                    body_access="open",
                ),
            ),
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name=RESTRICTED_CONTRACT,
                    shape="http_response",
                    grade="observed",
                    max_bytes=4096,
                    body_access="restricted",
                    erasable=True,
                ),
            ),
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name=RESTRICTED_FOREIGN_CONTRACT,
                    shape="foreign_span",
                    grade="observed",
                    max_bytes=4096,
                    body_access="restricted",
                    erasable=True,
                ),
            ),
            SourceInput(
                kind="source",
                source_id="src-open",
                spec=RemoteSourceSpec(uri="https://feeds.example.com/open.json"),
            ),
            SourceInput(
                kind="source",
                source_id="src-restricted",
                spec=RemoteSourceSpec(uri="https://feeds.example.com/restricted.json"),
            ),
            SourceInput(
                kind="source",
                source_id="src-restricted-cited",
                spec=RemoteSourceSpec(uri="https://feeds.example.com/restricted-cited.json"),
            ),
        )
        seed_tx.schema(_SecItem)
    assert seed_tx.receipt is not None and seed_tx.receipt.status == "accepted", seed_tx.receipt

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
    adm_cited = http.post(
        f"/api/v1/{instance_id}/sources/src-restricted-cited/admit-capture",
        json={
            "capture_contract": RESTRICTED_FOREIGN_CONTRACT,
            "content_base64": base64.b64encode(RESTRICTED_PAYLOAD).decode("ascii"),
        },
    )
    assert adm_cited.status_code == 200, adm_cited.text
    cited_digest = str(adm_cited.json()["capture_digest"])

    # Cite src-restricted-cited on a live Claim so we can compare cited vs uncited visibility.
    write_resp = http.post(
        f"/api/v1/{instance_id}/write",
        json={
            "because": "Cite a restricted Capture for cited-vs-uncited disclosure parity test",
            "changes": [
                {
                    "op": "create",
                    "label": "item-1",
                    "subject_kind": "sec.item",
                    "key": {"slug": "item-1"},
                },
                {
                    "op": "set",
                    "subject": {"created": "item-1"},
                    "field": "sec.item.status",
                    "value": "open",
                    "evidence": {"kind": "capture", "capture": cited_digest},
                },
            ],
            "accept": "if_allowed",
        },
    )
    assert write_resp.status_code == 200, write_resp.text
    assert write_resp.json()["status"] == "accepted", write_resp.json()

    return (
        str(adm_open.json()["capture_digest"]),
        str(adm_restricted.json()["capture_digest"]),
        cited_digest,
    )


def _sources_by_name(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["logical_source"]: row for row in payload["sources"]}


def test_source_summary_matches_c14_disclosure_across_real_http_routes(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http, instance_id, _key = playbill_http
    open_digest, restricted_digest, cited_digest = _seed_open_and_restricted_sources(
        http, instance_id, tmp_path
    )

    instance = get_playbill_manager().get(instance_id)
    restricted_env = parse_capture_envelope(
        instance.body_store().read(
            restricted_digest,
            access=BodyAccessContext(
                principal_id="test-setup", can_read_body=True, can_read_restricted=True
            ),
        )
    )
    restricted_body_digest = restricted_env.commitment.digest

    # --- Equivalent READ_ONLY caller (no cruxible_body_read_restricted) ---
    monkeypatch.setenv("CRUXIBLE_MODE", "read_only")
    reset_permissions()
    try:
        storage_reads: list[str] = []
        orig_store_read = ContentAddressedBodyStore.read

        def _spy_store_read(
            self: ContentAddressedBodyStore, digest: str, *, access: BodyAccessContext
        ) -> bytes:
            # Exclude asynchronous background consumer catch-up (next/facts, next/evidence)
            # so this spy observes strictly the HTTP request path under test.
            if not threading.current_thread().name.startswith("cruxible-consumer-"):
                storage_reads.append(digest)
            return orig_store_read(self, digest, access=access)

        monkeypatch.setattr(ContentAddressedBodyStore, "read", _spy_store_read)

        # 1. Cold projection read: internal landing projection indexes logical_source once
        #    for fresh landings; Capture body bytes are NEVER read, and response withholds
        #    envelope-derived fields for restricted Captures.
        cold_orient = http.get(f"/api/v1/{instance_id}/orient", params={"section": "sources"})
        assert cold_orient.status_code == 200, cold_orient.text
        assert restricted_body_digest not in storage_reads
        assert RESTRICTED_PAYLOAD.decode("ascii") not in cold_orient.text
        assert OPEN_PAYLOAD.decode("ascii") not in cold_orient.text

        # 2. Warm read (landing projection already up to date): storage boundary reads NEITHER
        #    the restricted Capture envelope NOR its body bytes for a READ_ONLY caller.
        storage_reads.clear()
        orient_ro = http.get(f"/api/v1/{instance_id}/orient", params={"section": "sources"})
        assert orient_ro.status_code == 200, orient_ro.text
        assert restricted_digest not in storage_reads
        assert cited_digest not in storage_reads
        assert restricted_body_digest not in storage_reads

        rows_ro = _sources_by_name(orient_ro.json())

        # Open source shows envelope metadata as expected.
        open_latest = rows_ro["src-open"]["latest"]
        assert open_latest["ref"] == f"Capture:{open_digest}"
        assert open_latest["observed_at"] is not None
        assert open_latest["size"] == len(OPEN_PAYLOAD)
        assert open_latest["status"] == "available"

        # Uncited & cited restricted sources withhold envelope-derived fields (observed_at,
        # size, status_detail, erased) while preserving landing metadata & existence.
        for src_name, cap_dig in (
            ("src-restricted", restricted_digest),
            ("src-restricted-cited", cited_digest),
        ):
            latest = rows_ro[src_name]["latest"]
            assert latest["ref"] == f"Capture:{cap_dig}"
            assert latest["capture"].startswith("CAP-")
            assert latest["landed_at"] is not None
            assert latest["status"] == "available"
            assert "observed_at" not in latest
            assert "size" not in latest
            assert "status_detail" not in latest
            assert "erased" not in latest

        # Compare against POST /get for UNCITED restricted Capture under SAME READ_ONLY caller.
        card_uncited = http.post(
            f"/api/v1/{instance_id}/get",
            json={"ref": f"Capture:{restricted_digest}"},
        )
        assert card_uncited.status_code == 200, card_uncited.text
        uncited_body = card_uncited.json()["card"]
        assert uncited_body["access"] == "restricted"
        assert uncited_body["status"] == "available"
        assert uncited_body["withheld"] is not None
        assert "source" not in uncited_body
        assert "observed_at" not in uncited_body
        assert "size" not in uncited_body
        assert "status_detail" not in uncited_body
        assert "erased" not in uncited_body

        # Compare against POST /get for CITED restricted Capture under SAME READ_ONLY caller:
        # accepted `captures` table provides source/observed_at/size while still withholding
        # envelope reads, status_detail, and erased.
        card_cited = http.post(
            f"/api/v1/{instance_id}/get",
            json={"ref": f"Capture:{cited_digest}"},
        )
        assert card_cited.status_code == 200, card_cited.text
        cited_body = card_cited.json()["card"]
        assert cited_body["access"] == "restricted"
        assert cited_body["withheld"] is not None
        assert cited_body["source"] == "src-restricted-cited"
        assert cited_body["observed_at"] is not None
        assert cited_body["size"] == len(RESTRICTED_PAYLOAD)
        assert "status_detail" not in cited_body
        assert "erased" not in cited_body

        # Compare against POST /captures/read for BOTH uncited and cited restricted Captures.
        for cap_dig in (restricted_digest, cited_digest):
            read_ro = http.post(
                f"/api/v1/{instance_id}/captures/read",
                json={"capture_digest": cap_dig},
            )
            assert read_ro.status_code == 200, read_ro.text
            read_ro_body = read_ro.json()
            assert read_ro_body["status"] == "restricted"
            assert read_ro_body["reason"] == "body_restricted"
            assert read_ro_body.get("envelope") is None
            assert read_ro_body.get("material") is None

        # Compare against GET /orient?section=activity under SAME READ_ONLY caller:
        # activity lists landing existence and logical_source, never body/size/observed_at.
        act_ro = http.get(f"/api/v1/{instance_id}/orient", params={"section": "activity"})
        assert act_ro.status_code == 200, act_ro.text
        landed_events = [
            row for row in act_ro.json()["activity"] if row["event"] == "capture_landed"
        ]
        restricted_events = [
            row for row in landed_events if row.get("ref") == f"Capture:{restricted_digest}"
        ]
        assert len(restricted_events) == 1
        assert restricted_events[0]["logical_source"] == "src-restricted"
        assert "size" not in restricted_events[0]
        assert "observed_at" not in restricted_events[0]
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
    _open_digest, restricted_digest, cited_digest = _seed_open_and_restricted_sources(
        http, instance_id, tmp_path
    )

    # An uncited source admission is not accepted instance provenance for erasure.
    uncited_preview = http.post(
        f"/api/v1/{instance_id}/captures/erase",
        json={
            "capture_digest": restricted_digest,
            "because": "Attempt to erase uncited admission.",
            "dry_run": True,
        },
    )
    assert uncited_preview.status_code == 409, uncited_preview.text
    assert uncited_preview.json()["error_code"] == "cruxible.capture.erasure_unavailable"

    # Erase the accepted cited restricted Capture body (preview then commit under admin mode).
    preview = http.post(
        f"/api/v1/{instance_id}/captures/erase",
        json={
            "capture_digest": cited_digest,
            "because": "Rotated secret payload.",
            "dry_run": True,
        },
    )
    assert preview.status_code == 200, preview.text
    committed = http.post(
        f"/api/v1/{instance_id}/captures/erase",
        json={
            "capture_digest": cited_digest,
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
        latest_ro = _sources_by_name(orient_ro.json())["src-restricted-cited"]["latest"]
        assert "erased" not in latest_ro
        assert "status_detail" not in latest_ro
        assert "observed_at" not in latest_ro
        assert "size" not in latest_ro

        card_ro = http.post(
            f"/api/v1/{instance_id}/get",
            json={"ref": f"Capture:{cited_digest}"},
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
        latest_gw = _sources_by_name(orient_gw.json())["src-restricted-cited"]["latest"]
        assert latest_gw["status"] == "unavailable"
        assert "erased" in latest_gw["status_detail"]
        assert latest_gw["erased"]["because"] == "Rotated secret payload."

        card_gw = http.post(
            f"/api/v1/{instance_id}/get",
            json={"ref": f"Capture:{cited_digest}"},
        )
        assert card_gw.status_code == 200, card_gw.text
        card_gw_body = card_gw.json()["card"]
        assert card_gw_body["status"] == "unavailable"
        assert card_gw_body["erased"]["because"] == "Rotated secret payload."
    finally:
        monkeypatch.delenv("CRUXIBLE_MODE")
        reset_permissions()


def test_source_capture_history_keysets_and_disclosure(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.mcp import handlers

    http, iid, _ = playbill_http
    open_digest, restricted_digest, _ = _seed_open_and_restricted_sources(http, iid, tmp_path)
    client = CruxibleClient(base_url="http://cruxible")
    client._client = http  # type: ignore[assignment]
    monkeypatch.setattr(handlers, "_get_client", lambda: client)
    digests = [open_digest]
    for data in (OPEN_PAYLOAD, b'{"other":true}', OPEN_PAYLOAD):
        result = client.admit_source_capture(
            iid,
            "src-open",
            {
                "capture_contract": OPEN_CONTRACT,
                "observed_at": "2025-01-01T00:00:00Z",
                "content_base64": base64.b64encode(data).decode("ascii"),
            },
        )
        digests.append(result.capture_digest)
    assert digests[1] == digests[3] != digests[2]
    first = handlers.handle_playbill_source_capture_landings(iid, "src-open", limit=1)
    assert first.next_cursor and len(first.landings) == 1
    rest = client.source_capture_landings(iid, "src-open", cursor=first.next_cursor, limit=3)
    assert rest.next_cursor is None
    rows = first.landings + rest.landings
    assert [x.ref for x in rows] == [f"Capture:{x}" for x in reversed(digests)]
    assert [x.size for x in rows] == [
        len(OPEN_PAYLOAD),
        len(b'{"other":true}'),
        len(OPEN_PAYLOAD),
        len(OPEN_PAYLOAD),
    ]
    assert len({x.record_id for x in rows}) == 4
    assert rows == tuple(sorted(rows, key=lambda x: (x.landed_at, x.record_id), reverse=True))
    assert not client.source_capture_landings(iid, "missing").landings
    url = f"/api/v1/{iid}/sources/src-restricted/landings"
    assert http.get(url, params={"cursor": first.next_cursor}).status_code == 400
    assert http.get(url, params={"limit": 0}).status_code == 422
    (authorized,) = client.source_capture_landings(iid, "src-restricted").landings
    assert authorized.size == len(RESTRICTED_PAYLOAD) and authorized.observed_at
    monkeypatch.setenv("CRUXIBLE_MODE", "read_only")
    reset_permissions()
    try:
        reads = []
        original = ContentAddressedBodyStore.read

        def spy(
            self: ContentAddressedBodyStore, digest: str, *, access: BodyAccessContext
        ) -> bytes:
            if not threading.current_thread().name.startswith("cruxible-consumer-"):
                reads.append(digest)
            return original(self, digest, access=access)

        monkeypatch.setattr(ContentAddressedBodyStore, "read", spy)
        response = http.get(url)
        assert response.status_code == 200, response.text
        (restricted,) = response.json()["landings"]
        assert restricted["ref"] == f"Capture:{restricted_digest}"
        assert restricted["status"] == "available"
        assert {"observed_at", "size", "status_detail", "erased"}.isdisjoint(restricted)
        assert reads == []
    finally:
        monkeypatch.delenv("CRUXIBLE_MODE")
        reset_permissions()
