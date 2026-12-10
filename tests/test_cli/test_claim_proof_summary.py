"""S1: a Claim's `--detail proof` is its verdict and cited Captures; proof-full is whole."""

from __future__ import annotations

import json
from typing import Any

import pytest
from click.testing import CliRunner

from cruxible_client.contracts.get_reads import GetRequest, GetResult
from cruxible_core.cli.main import cli

BASE = ["--server-url", "https://proof.invalid", "--instance-id", "inst"]
CAPTURE = "sha256:" + "ab" * 32
PROOF: dict[str, Any] = {
    "envelope": {"big": "x" * 2000},
    "facts": [
        {"schema_id": "cruxible.claim.current_verdict", "value": {"verdict": "supported"}},
        {"schema_id": "cruxible.claim.statement", "value": {"subject": "acme/widget"}},
    ],
    "admission_accounts": [
        {
            "capture_digest": CAPTURE,
            "status": "admitted",
            "capture_contract_identity": "CaptureContract:acme.catalog",
            "citation_role": "evidence",
        }
    ],
}


def _result(detail: str) -> GetResult:
    return GetResult.model_validate(
        {
            "ref": "CLM-0123456789ab",
            "kind": "claim",
            "detail": detail,
            "coordinate": {"git_oid": "a" * 12, "generation": 3},
            "evaluation_time": "2026-11-16T00:00:00Z",
            "proof": PROOF,
        }
    )


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[GetRequest]:
    seen: list[GetRequest] = []

    class Client:
        def get(self, instance_id: str, *, request: GetRequest) -> GetResult:
            seen.append(request)
            return _result(request.detail)

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: Client())
    return seen


def test_cli_proof_on_a_claim_is_its_verdict_and_cited_captures(sent: list[GetRequest]) -> None:
    brief = CliRunner().invoke(cli, [*BASE, "get", "CLM-0123456789ab", "--detail", "proof"])
    full = CliRunner().invoke(cli, [*BASE, "get", "CLM-0123456789ab", "--detail", "proof-full"])
    as_json = CliRunner().invoke(
        cli, [*BASE, "get", "CLM-0123456789ab", "--detail", "proof", "--json"]
    )

    assert brief.exit_code == full.exit_code == as_json.exit_code == 0, brief.output
    assert [request.detail for request in sent] == ["proof", "proof", "proof"]
    assert "verdict: supported" in brief.output
    assert "CAP-abababababab  admitted  CaptureContract:acme.catalog  evidence" in brief.output
    assert "x" * 50 not in brief.output
    assert "x" * 50 in full.output
    payload = json.loads(as_json.output[as_json.output.index("{") :])
    assert payload["proof"]["verdict"] == "supported" and "envelope" not in payload["proof"]


def test_mcp_proof_on_a_claim_is_a_summary_and_proof_full_is_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cruxible_core.mcp import handlers

    monkeypatch.setattr(
        handlers,
        "_daemon_call",
        lambda call, **_: _result("proof"),
    )
    brief = handlers.handle_playbill_get("inst", ref="CLM-0123456789ab", detail="proof")
    full = handlers.handle_playbill_get("inst", ref="CLM-0123456789ab", detail="proof_full")

    assert brief.proof is not None and brief.proof["captures"][0].startswith("CAP-abababababab")
    assert full.proof == PROOF


def test_cli_detail_full_aliases_proof_full(sent: list[GetRequest]) -> None:
    proof_full = CliRunner().invoke(
        cli, [*BASE, "get", "CLM-0123456789ab", "--detail", "proof-full"]
    )
    full_alias = CliRunner().invoke(cli, [*BASE, "get", "CLM-0123456789ab", "--detail", "full"])
    full_json = CliRunner().invoke(
        cli, [*BASE, "get", "CLM-0123456789ab", "--detail", "full", "--json"]
    )

    assert proof_full.exit_code == full_alias.exit_code == full_json.exit_code == 0, (
        full_alias.output
    )
    assert [request.detail for request in sent] == ["proof", "proof", "proof"]
    assert full_alias.output == proof_full.output
    payload = json.loads(full_json.output[full_json.output.index("{") :])
    assert payload["proof"] == PROOF


def test_proof_full_and_proof_hyphen_full_are_reconciled_across_cli_mcp_and_sdk(
    sent: list[GetRequest],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cruxible_core.mcp import handlers

    # CLI accepts both proof-full and proof_full identically.
    hyphen = CliRunner().invoke(cli, [*BASE, "get", "CLM-0123456789ab", "--detail", "proof-full"])
    underscore = CliRunner().invoke(
        cli, [*BASE, "get", "CLM-0123456789ab", "--detail", "proof_full"]
    )
    assert hyphen.exit_code == underscore.exit_code == 0, underscore.output
    assert hyphen.output == underscore.output
    assert [request.detail for request in sent] == ["proof", "proof"]

    # MCP accepts both proof_full and proof-full identically.
    monkeypatch.setattr(handlers, "_daemon_call", lambda call, **_: _result("proof"))
    mcp_underscore = handlers.handle_playbill_get(
        "inst", ref="CLM-0123456789ab", detail="proof_full"
    )
    mcp_hyphen = handlers.handle_playbill_get("inst", ref="CLM-0123456789ab", detail="proof-full")
    assert mcp_underscore.proof == PROOF
    assert mcp_hyphen.proof == PROOF

    # GetRequest wire model normalizes both spellings to "proof".
    assert GetRequest(ref="CLM-0123456789ab", detail="proof-full").detail == "proof"  # type: ignore[arg-type]
    assert GetRequest(ref="CLM-0123456789ab", detail="proof_full").detail == "proof"  # type: ignore[arg-type]

    # SDK cx.get normalizes proof-full / proof_full to wire "proof".
    from datetime import UTC, datetime

    from cruxible_client.authoring.sdk import Cruxible

    seen_sdk: list[GetRequest] = []

    class _SdkClient:
        def get(self, instance_id: str, *, request: GetRequest) -> GetResult:
            seen_sdk.append(request)
            return GetResult.model_validate(
                {
                    "ref": "Document:design",
                    "kind": "document",
                    "detail": request.detail,
                    "coordinate": {"git_oid": "a" * 12, "generation": 3},
                    "accepted_coordinate": {
                        "git_oid": "a" * 40,
                        "semantic_root": "sha256:" + "1" * 64,
                        "generation_root": "sha256:" + "2" * 64,
                        "compiler_digest": "sha256:" + "3" * 64,
                    },
                    "evaluation_time": "2026-11-16T00:00:00Z",
                    "proof": {"envelope": {"document_id": "design"}},
                }
            )

    cx = Cruxible(
        client=_SdkClient(),  # type: ignore[arg-type]
        instance_id="inst",
        workspace=None,
        access_profile=None,  # type: ignore[arg-type]
        clock=lambda: datetime(2026, 11, 16, tzinfo=UTC),
    )
    card_hyphen = cx.get("Document:design", detail="proof-full")
    card_underscore = cx.get("Document:design", detail="proof_full")
    assert card_hyphen.value == card_underscore.value == {"envelope": {"document_id": "design"}}
    assert [req.detail for req in seen_sdk] == ["proof", "proof"]
