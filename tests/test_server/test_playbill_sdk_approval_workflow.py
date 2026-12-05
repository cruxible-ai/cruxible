"""The public example composes real V3 review, signature, acceptance and repair."""

from __future__ import annotations

import runpy
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization

from cruxible_client import Cruxible
from cruxible_client.advanced import LocalEd25519ApprovalSigner
from cruxible_client.transport.http import CruxibleClient


def test_public_claim_review_and_repair_example(playbill_http, tmp_path: Path, monkeypatch) -> None:
    http, instance_id, private_path = playbill_http
    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http
    workspace = tmp_path / "demo-workspace"
    workspace.mkdir()
    pb = Cruxible._from_client(transport, instance_id=instance_id, workspace=workspace)
    # Lose the local draft and then the submission response. Both recovery
    # boundaries must reuse the daemon-owned intent and candidate identities.
    from cruxible_client.authoring.sdk import Intent

    submit = Intent.submit
    recovered = []

    def submit_after_reopen(intent, *, accept="if_allowed"):
        reopened = pb.resume_intent(intent.intent_id)
        assert reopened.revision == intent.revision and not reopened.refused
        submit(reopened, accept=accept)
        again = pb.resume_intent(intent.intent_id)
        assert again.proposal.proposal_id == reopened.proposal.proposal_id
        recovered.append(again.proposal.proposal_id)
        intent._candidate_status = again._candidate_status
        return intent

    monkeypatch.setattr(Intent, "submit", submit_after_reopen)
    private = serialization.load_ssh_private_key(private_path.read_bytes(), password=None)
    signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=private_path,
        expected_public_key=private.public_key().public_bytes_raw().hex(),
        forbidden_roots=(workspace, tmp_path / "server-state"),
    )
    example = (
        Path(__file__).resolve().parents[2]
        / "packages/cruxible-client/examples/claim_review_repair.py"
    )
    run = runpy.run_path(str(example))["run"]
    reviews = []

    def approve(reviewed):
        details = reviewed.details
        assert details.candidate["tag"] == "playbill-validated-candidate-v3"
        assert details.members and not details.redactions
        assert details.provenance["actor_id"] == "operator"
        reviews.append(details.candidate_digest)
        return True

    result = run(pb, workspace, signer, review_decision=approve, accept_decision=lambda _: True)
    assert len(reviews) == 2 and reviews[0] != reviews[1]
    assert result["value"] == 49 and result["verdict"] == "supported"
    assert result["revision"] == 2
    assert len(set(recovered)) == 2


def test_cx_signer_opens_the_registered_key_without_a_principal_read(
    playbill_http, tmp_path: Path, monkeypatch
) -> None:
    """`cx.signer(ID, key=...)` on a real instance opens the key file alone; its public
    key is the one the instance holds for that principal (read here only to compare)."""

    http, instance_id, private_path = playbill_http
    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http
    workspace = tmp_path / "demo-workspace"
    workspace.mkdir()
    cx = Cruxible._from_client(transport, instance_id=instance_id, workspace=workspace)
    registered = cx.get("Principal:reviewer").value.public_key
    monkeypatch.setattr(Cruxible, "get", lambda *a, **k: pytest.fail("a signer reads nothing"))

    signer = cx.signer("reviewer", key=private_path)

    assert (signer.signer_id, signer.public_key) == ("reviewer", registered)
