"""End-to-end tests for W4C CLI glue: lease verbs, next flags, evidence-only review, landings."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from cruxible_client import cite
from cruxible_client.contracts.principals import PRINCIPAL_ID_HEADER
from cruxible_client.contracts.write import SelfEvidence
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.cli.commands.playbill import _compact_line_run_payload
from cruxible_core.cli.main import cli
from tests.test_server.test_source_summary_disclosure import (
    OPEN_CONTRACT,
    OPEN_PAYLOAD,
    _seed_open_and_restricted_sources,
)
from tests.test_server.test_tx_and_plain_reads import Mitigation, _make_sdk


def _invoke_cli(
    http: TestClient,
    instance_id: str,
    monkeypatch: pytest.MonkeyPatch,
    *args: str,
    principal_id: str = "operator",
) -> Any:
    client = CruxibleClient(base_url="http://testserver", principal_id=principal_id)
    client._client = http  # type: ignore[assignment]
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: client)
    return CliRunner().invoke(
        cli,
        [
            "--server-url",
            "http://testserver",
            "--instance-id",
            instance_id,
            "--principal-id",
            principal_id,
            *args,
        ],
    )


def test_cli_lease_lifecycle_and_next_flags(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http, iid, _ = playbill_http
    cx = _make_sdk(http, iid, tmp_path / "ws")

    http.headers[PRINCIPAL_ID_HEADER] = "reviewer"
    with cx.tx(because="Queue one proposal for CLI lease tests.", accept="never") as tx:
        tx.schema(Mitigation)
    del http.headers[PRINCIPAL_ID_HEADER]

    pol_get = _invoke_cli(http, iid, monkeypatch, "lease", "policy", "--json")
    assert pol_get.exit_code == 0, pol_get.output
    assert json.loads(pol_get.output) == {"default_ttl_seconds": 300, "max_ttl_seconds": 3600}

    pol_set = _invoke_cli(
        http, iid, monkeypatch, "lease", "policy", "--default-ttl", "120", "--json"
    )
    assert pol_set.exit_code == 0, pol_set.output
    assert json.loads(pol_set.output) == {"default_ttl_seconds": 120, "max_ttl_seconds": 3600}

    nxt = _invoke_cli(http, iid, monkeypatch, "next", "--skip-workspace-scan", "--json")
    assert nxt.exit_code == 0, nxt.output
    nxt_payload = json.loads(nxt.output)
    assert nxt_payload["items"]
    assert "workspace_sources" in nxt_payload["unobserved_domains"]
    item_id = nxt_payload["items"][0]["item_id"]

    claimed = _invoke_cli(
        http, iid, monkeypatch, "lease", "claim", item_id, "--ttl", "120", "--json"
    )
    assert claimed.exit_code == 0, claimed.output
    claimed_payload = json.loads(claimed.output)
    assert claimed_payload["item_id"] == item_id
    token = claimed_payload["lease_token"]
    assert token

    hidden_text = _invoke_cli(http, iid, monkeypatch, "next", "--skip-workspace-scan")
    assert hidden_text.exit_code == 0, hidden_text.output
    assert "Leased: 1 item hidden by active leases." in hidden_text.output

    shown_text = _invoke_cli(
        http, iid, monkeypatch, "next", "--skip-workspace-scan", "--include-claimed"
    )
    assert shown_text.exit_code == 0, shown_text.output
    assert "Leased: 1 item active in queue (included)." in shown_text.output
    assert "hidden by active leases." not in shown_text.output

    shown = _invoke_cli(
        http, iid, monkeypatch, "next", "--skip-workspace-scan", "--include-claimed", "--json"
    )
    assert shown.exit_code == 0, shown.output
    shown_payload = json.loads(shown.output)
    assert shown_payload["leased_count"] == 1
    assert any(
        row["item_id"] == item_id and row["lease"]["principal_id"] == "operator"
        for row in shown_payload["items"]
    )

    renewed = _invoke_cli(
        http,
        iid,
        monkeypatch,
        "lease",
        "renew",
        item_id,
        "--ttl",
        "240",
        "--token",
        token,
        "--json",
    )
    assert renewed.exit_code == 0, renewed.output
    assert json.loads(renewed.output)["lease"]["principal_id"] == "operator"

    released = _invoke_cli(
        http, iid, monkeypatch, "lease", "release", item_id, "--token", token, "--json"
    )
    assert released.exit_code == 0, released.output
    assert json.loads(released.output) == {"item_id": item_id}


def test_cli_proposal_review_evidence_only(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http, iid, _ = playbill_http
    ws = tmp_path / "ws"
    cx = _make_sdk(http, iid, ws)
    (ws / "spec.md").write_text("# Policy\n\nIndependent primary text.\n", encoding="utf-8")

    prose = "Self-source persuasive text hidden by evidence-only."
    rationale = "Author rationale hidden by evidence-only."
    with cx.tx(because=rationale, accept="never") as tx:
        tx.schema(Mitigation)
        tx.put(Mitigation(id="a", owner="ops", active=True), cite=SelfEvidence(self=prose))
        tx.put(Mitigation(id="b", owner="ops", active=False), cite=cite("spec.md:3"))
    assert tx.receipt and tx.receipt.proposal_id

    res = _invoke_cli(
        http,
        iid,
        monkeypatch,
        "proposal",
        "review",
        tx.receipt.proposal_id,
        "--evidence-only",
        "--include-changes",
        "--json",
    )
    assert res.exit_code == 0, res.output
    assert rationale not in res.output
    assert prose not in res.output
    assert "Independent primary text." in res.output


def test_cli_source_landings(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http, iid, _ = playbill_http
    open_digest, _, _ = _seed_open_and_restricted_sources(http, iid, tmp_path)
    cx = _make_sdk(http, iid, tmp_path / "ws")

    second = cx._client.admit_source_capture(
        iid,
        "src-open",
        {
            "capture_contract": OPEN_CONTRACT,
            "observed_at": "2025-01-01T00:00:00Z",
            "content_base64": base64.b64encode(b'{"v":2}').decode("ascii"),
        },
    )

    page1 = _invoke_cli(
        http, iid, monkeypatch, "source", "landings", "src-open", "--limit", "1", "--json"
    )
    assert page1.exit_code == 0, page1.output
    payload1 = json.loads(page1.output)
    assert payload1["source_id"] == "src-open"
    assert len(payload1["landings"]) == 1
    assert payload1["landings"][0]["ref"] == f"Capture:{second.capture_digest}"
    cursor = payload1["next_cursor"]
    assert cursor

    page2 = _invoke_cli(
        http,
        iid,
        monkeypatch,
        "source",
        "landings",
        "src-open",
        "--limit",
        "5",
        "--cursor",
        cursor,
    )
    assert page2.exit_code == 0, page2.output
    assert f"Capture:{open_digest}" in page2.output
    assert f"{len(OPEN_PAYLOAD)} bytes" in page2.output


def test_compact_line_run_payload_surfaces_mandate_name() -> None:
    oid = "a" * 40
    compact = _compact_line_run_payload(
        {
            "status": "succeeded",
            "procedure_identity": {"kind": "procedure", "name": "demo"},
            "bound_coordinate": {"git_oid": oid},
            "evaluation_time": "2026-12-16T00:00:00Z",
            "run_id": "RUN-1234",
            "mandate_name": "settle-demo",
        }
    )
    assert compact["coordinate_oid"] == oid
    assert compact["mandate_name"] == "settle-demo"
