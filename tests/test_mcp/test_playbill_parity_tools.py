"""MCP parity tools reuse existing daemon operations."""

from __future__ import annotations

from typing import Any, get_args

from cruxible_client import contracts
from cruxible_client.authoring.examples import AuthoringExampleName
from cruxible_core.mcp import handlers
from tests.core_support._claim_type_support import claim_type_input_example


def _coordinate() -> contracts.AcceptedCoordinate:
    return contracts.AcceptedCoordinate(
        git_oid="1" * 40,
        semantic_root="sha256:" + "2" * 64,
        generation_root="sha256:" + "3" * 64,
        compiler_digest="sha256:" + "4" * 64,
    )


def test_public_example_vocabulary_exactly_matches_authoring_input_examples() -> None:
    assert get_args(contracts.AuthoringExampleName) == get_args(AuthoringExampleName)


def test_readmit_and_migration_delegate_to_existing_client_routes(
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    calls: list[str] = []

    class StubClient:
        def readmit_proposal(
            self, instance_id: str, proposal_id: str, **_control: object
        ) -> contracts.ProposalReadmitResult:
            calls.append(f"readmit:{proposal_id}")
            inspection = contracts.ProposalInspection(
                proposal={}, accepted_coordinate=_coordinate()
            )
            return contracts.ProposalReadmitResult(
                tag="playbill-proposal-readmit-result-v1",
                source_proposal_id=proposal_id,
                operation_digest="sha256:" + "5" * 64,
                proposal=inspection,
            )

        def migrate_claim_type(
            self,
            instance_id: str,
            *,
            request: dict[str, Any],
        ) -> contracts.ClaimTypeMigrationResult:
            calls.append(f"migrate:{request['tag']}")
            return contracts.ClaimTypeMigrationResult(
                operation_digest="sha256:" + "6" * 64,
                semantic_delta=[],
                dependents=[],
                proposal=contracts.ProposalInspection(
                    proposal={}, accepted_coordinate=_coordinate()
                ),
            )

    monkeypatch.setattr(handlers, "_get_client", lambda: StubClient())
    readmitted = handlers.handle_playbill_readmit_proposal("inst_test", "proposal-1")
    migrated = handlers.handle_playbill_migrate_claim_type(
        "inst_test",
        {
            "tag": "playbill-claim-type-migration-request-v3",
            "mode": "submit",
            "successor": claim_type_input_example().model_dump(mode="json"),
            "dependents": [],
        },
    )
    assert readmitted.source_proposal_id == "proposal-1"
    assert migrated.dependents == []
    assert calls == [
        "readmit:proposal-1",
        "migrate:playbill-claim-type-migration-request-v3",
    ]
