"""Uncommitted evaluation records are not pending proposals."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest

from cruxible_client.contracts.file_catalog import FileCatalog, FileCatalogEntry
from cruxible_core.service.authoring.documents import (
    service_activate_playbill_proposal,
    service_submit_playbill_approval,
)
from cruxible_core.service.evidence import file_catalog
from tests.support.evidence_files import remove_later
from tests.test_ledger.test_activation import _sign
from tests.test_service.test_playbill_documents import TIMESTAMP, _instance
from tests.test_service.test_playbill_file_catalog import service_compile_playbill_files


def _orphan(instance, proposal_id: str) -> None:  # type: ignore[no-untyped-def]
    # An evaluation can survive an interrupted submission before admission,
    # the publication commit point; drop the admission to reproduce that.
    evidence = instance.proposal_evidence()
    remove_later(evidence.proposals / f"{proposal_id.removeprefix('sha256:')}.json")


@pytest.mark.parametrize(
    ("admitted", "settled", "pending"),
    [(False, False, False), (True, False, True), (True, True, False)],
)
def test_pending_documents_require_an_unsettled_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    admitted: bool,
    settled: bool,
    pending: bool,
) -> None:
    instance, _owner, reviewer = _instance(tmp_path)
    repository = tmp_path / "authoring"
    source = repository / "specs" / "design.md"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"# Cruxible v1\n")
    catalog = FileCatalog(
        catalog_kind="portable",
        entries=(
            FileCatalogEntry(
                name="playbill-design",
                locator="specs/design.md",
                document_id="design",
                document_kind="design",
                title="Cruxible design",
                media_type="text/markdown",
                required_tier="graph_write",
                governance_scope=("project:playbill",),
            ),
        ),
    )
    bundle = service_compile_playbill_files(instance, catalog=catalog, repository_root=repository)
    proposed = file_catalog.service_propose_playbill_file_bundle(
        instance,
        bundle=bundle,
        file="playbill-design",
        actor_id="owner",
        proposal_name="catalog-design",
        timestamp=TIMESTAMP,
    ).proposal
    assert proposed.candidate is not None
    if settled:
        service_submit_playbill_approval(
            instance,
            proposal_id=proposed.admission.proposal_id,
            attestation=_sign(
                reviewer,
                proposed.candidate.candidate_digest,
                proposed.candidate.candidate.parent_semantic_root,
            ).attestation,
            authenticated_submitter="relay",
        )
        service_activate_playbill_proposal(
            instance, proposal_id=proposed.admission.proposal_id, activated_by="owner"
        )
    if not admitted:
        _orphan(instance, proposed.admission.proposal_id)
    evidence_type = type(instance.proposal_evidence())
    read_candidate = Mock(wraps=evidence_type.read_candidate)
    monkeypatch.setattr(
        evidence_type, "read_candidate", lambda store, digest: read_candidate(store, digest)
    )

    result = file_catalog._pending_body_digests(instance, instance.accepted_coordinate())

    body = bundle.documents[0].source.body_digest
    assert result == ({"design": {body}} if pending else {})
    if pending:
        read_candidate.assert_called_once()
        assert read_candidate.call_args.args[1] == proposed.candidate.candidate_digest
    else:
        read_candidate.assert_not_called()
