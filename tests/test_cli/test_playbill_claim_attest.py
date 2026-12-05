"""One-call CLI Claim attestation signs locally before evidence append."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from cruxible_client.errors import InstanceScopeError
from cruxible_core.cli.main import cli
from tests.test_claims.test_claim_type_migrations import _accepted_claim_world
from tests.test_client._attestation_support import ServiceAttestationClient


def test_cli_claim_attest_uses_the_real_local_key_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance, claim_id, owner = _accepted_claim_world(tmp_path)

    class InstanceScopedClient(ServiceAttestationClient):
        def server_info(self):  # type: ignore[no-untyped-def]
            raise InstanceScopeError("cruxible_server_info", instance.descriptor.instance_id)

    client = InstanceScopedClient(instance, actor_id="owner", state_dir=tmp_path / "server-state")
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: client)
    monkeypatch.setenv("CRUXIBLE_PRINCIPAL_KEY", str(owner.private_key_path))

    result = CliRunner().invoke(
        cli,
        [
            "--server-url",
            "https://playbill.invalid",
            "--instance-id",
            instance.descriptor.instance_id,
            "claim",
            "attest",
            claim_id,
            "--support",
            "--because",
            "examined through CLI",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output[result.output.index("{") :])
    assert payload["tag"] == "playbill-claim-attestation-append-result-v1"
    assert len(instance.claim_attestation_evidence_store().events()) == 1
    serialized = json.dumps(payload, sort_keys=True)
    assert str(owner.private_key_path) not in serialized


@pytest.mark.parametrize("flags", [[], ["--support", "--unsure"]])
def test_cli_claim_attest_requires_exactly_one_stance(flags: list[str]) -> None:
    result = CliRunner().invoke(
        cli,
        [
            "--server-url",
            "https://playbill.invalid",
            "--instance-id",
            "inst_test",
            "claim",
            "attest",
            "CLM-" + "a" * 32,
            *flags,
        ],
    )
    assert result.exit_code == 2


def test_cli_claim_attest_prints_what_was_recorded_and_whether_it_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance, claim_id, owner = _accepted_claim_world(tmp_path)
    client = ServiceAttestationClient(
        instance, actor_id="owner", state_dir=tmp_path / "server-state"
    )
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: client)
    monkeypatch.setenv("CRUXIBLE_PRINCIPAL_KEY", str(owner.private_key_path))

    result = CliRunner().invoke(
        cli,
        [
            "--server-url",
            "https://playbill.invalid",
            "--instance-id",
            instance.descriptor.instance_id,
            "claim",
            "attest",
            claim_id,
            "--contradict",
        ],
    )

    assert result.exit_code == 0, result.output
    ((event, _payload),) = instance.claim_attestation_evidence_store().events()
    lines = result.stdout.splitlines()
    from cruxible_client.contracts.claim_handles import short_claim_id

    recorded = next(line for line in lines if line.startswith("Recorded "))
    assert recorded.startswith(f"Recorded contradict on {short_claim_id(claim_id)} at ")
    assert recorded.endswith(f"(event {event.event_digest})")
    counts = next(line for line in lines if line.startswith("counts toward verdict: "))
    # A recorded examined attestation, and this ClaimType has no consequence policy.
    assert counts.startswith("counts toward verdict: no (")
    assert "{" not in result.stdout
