"""SDK and declarative CLI/MCP author, submit, accept and run the same queries."""

import json

import pytest
from click.testing import CliRunner
from cryptography.hazmat.primitives.serialization import load_ssh_private_key

from cruxible_client import contracts as api
from cruxible_client.authoring.examples import (
    query_claims_by_type_example,
    query_ontology_example,
    query_procedures_example,
)
from cruxible_client.authoring.sdk import Cruxible, Proposal
from cruxible_client.authoring.signing import LocalEd25519ApprovalSigner
from cruxible_client.contracts.authoring.inputs import (
    ClaimTypeInput,
    QueryDefinitionInput,
)
from cruxible_client.contracts.get_reads import GetQueryCard
from cruxible_client.contracts.query.authored import QuerySpecInput
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.cli.main import cli
from cruxible_core.mcp import handlers
from tests.test_authoring.test_authoring_change_set_intents import _predicate_type


def query_authored_example() -> QueryDefinitionInput:
    return QueryDefinitionInput(
        kind="query_definition",
        query_definition=QuerySpecInput.model_validate(
            {
                "query": "project.authored_work_items",
                "from": {"item": "project.work_item"},
                "where": 'item.status == "ready"',
                "fields": ["item", "item.status"],
            }
        ),
    )


@pytest.mark.parametrize("surface", ["sdk", "cli", "mcp"])
@pytest.mark.parametrize(
    "example",
    [
        query_ontology_example,
        query_procedures_example,
        query_claims_by_type_example,
        query_authored_example,
    ],
)
def test_named_query_complete_workflow(playbill_http, tmp_path, monkeypatch, surface, example):
    transport, instance_id, private_key = playbill_http
    client = CruxibleClient(base_url="http://cruxible")
    client._client = transport
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    pb = Cruxible._from_client(client, instance_id=instance_id, workspace=workspace)
    definition = example()
    ordinary = example in (query_claims_by_type_example, query_authored_example)
    definitions = (
        (
            ClaimTypeInput(
                kind="claim_type", claim_type=_predicate_type("project.work_item.status")
            ),
            definition,
        )
        if ordinary
        else (definition,)
    )
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: client)
    monkeypatch.setattr(handlers, "_get_client", lambda: client)

    def invoke(*args):
        result = CliRunner().invoke(
            cli,
            ["--server-url", "http://cruxible", "--instance-id", instance_id, *args, "--json"],
        )
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout)

    if surface == "sdk":
        with pb.tx(because="Author named query.", accept="never") as tx:
            tx.add_definitions(*definitions)
        assert tx.receipt is not None and tx.receipt.proposal_id is not None
        proposal = Proposal(pb, tx.receipt.proposal_id)
    elif surface == "cli":
        payload_file = tmp_path / "query.json"
        payload_file.write_text(
            json.dumps(
                {
                    "because": "Author named query.",
                    "definitions": [item.model_dump(mode="json") for item in definitions],
                }
            ),
            encoding="utf-8",
        )
        preview = invoke("write", str(payload_file), "--dry-run")
        assert preview["status"] in {"would_accept", "would_await_approval"}, preview
        submitted = invoke("write", str(payload_file), "--no-accept")
        assert submitted["proposal"] is not None, submitted
        proposal = Proposal(pb, submitted["proposal"]["proposal_id"])
    else:
        raw_defs = [item.model_dump(mode="json") for item in definitions]
        preview = handlers.handle_playbill_write(
            instance_id, because="Author named query.", definitions=raw_defs, dry_run=True
        )
        assert preview.status in {"would_accept", "would_await_approval"}, preview
        submitted = handlers.handle_playbill_write(
            instance_id, because="Author named query.", definitions=raw_defs, accept="never"
        )
        assert submitted.proposal is not None, submitted
        proposal = Proposal(pb, submitted.proposal.proposal_id)
    key = load_ssh_private_key(private_key.read_bytes(), password=None)
    signer = LocalEd25519ApprovalSigner(
        signer_id="reviewer",
        private_key_path=private_key,
        public_key=key.public_key().public_bytes_raw().hex(),
    )
    reviewed = proposal.review()
    receipt = proposal.approve(signer=signer, reviewed=reviewed)
    assert receipt.activation is not None and receipt.activation.status == "accepted"
    name = definition.query_definition.identity.name
    if example is query_authored_example:
        card = pb.get(f"QueryDefinition:{name}").value
        assert isinstance(card, GetQueryCard)
        assert isinstance(card.definition, QuerySpecInput)
        assert card.definition.query == name
        assert card.definition.from_ == definition.query_definition.from_
    if surface == "cli":
        page = api.QueryResultRecord.model_validate(
            invoke("query", "--name", name, "--receipt", "full")
        )
    elif surface == "mcp":
        page = handlers.handle_playbill_query(instance_id, name=name, receipt="full")
    else:
        page = pb.query(name=name, receipt="full").page
    replay = page.receipt.replay
    assert replay is not None
    assert replay.result.verdict == "completed"
    assert replay.execution.definition_digest == page.receipt.spec_digest
    if not ordinary:
        assert replay.result.result_shape == "artifact_definition"
        assert not replay.result.truncation.truncated
        definitions = tuple(row.artifact for row in replay.result.rows if row.artifact)
        if example is query_procedures_example:
            assert definitions == ()
