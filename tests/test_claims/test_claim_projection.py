"""PC-B canonical Claim projection facts and schema coverage."""

from __future__ import annotations

from pathlib import Path

from cruxible_core.service.authoring.documents import AcceptedCoordinate
from cruxible_core.service.claims.claims import (
    service_get_playbill_claim,
)
from tests.core_support._claim_authoring_support import (
    TIMESTAMP,
    _activate_direct_claim,
    _authoring,
    create_subjects,
    service_propose_playbill_claim,
)

# Counts projections and Documents from genesis: no base kit add.
from tests.core_support._support import initialize_without_base_kit as initialize_local
from tests.test_claims.test_claims import _subject


def test_rebuilt_canonical_claim_facts_include_all_core_schemas(tmp_path: Path) -> None:
    instance, owner = initialize_local(tmp_path)
    # A Claim never creates its Subject: the work item is accepted first.
    create_subjects(instance, (_subject(),), timestamp=TIMESTAMP)
    proposed = service_propose_playbill_claim(
        instance,
        authoring=_authoring(),
        actor_id="owner",
        proposal_name="projection-parity",
        timestamp=TIMESTAMP,
    )
    _activate_direct_claim(instance, owner, proposed)
    canonical = service_get_playbill_claim(
        instance,
        identity=proposed.claim_identity,
        at=AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
    )
    assert canonical.envelope["artifact_digest"] == proposed.artifact_digest
    assert canonical.statement.lifecycle == "live"
    assert canonical.statement.predecessor_digest is None
    canonical_facts = {
        (str(fact["schema_id"]), str(fact["fact_key"])): fact for fact in canonical.facts
    }
    assert {
        "cruxible.claim.statement",
        "cruxible.claim.attestation_coverage",
        "cruxible.claim.current_verdict",
        "cruxible.claim.evidence_basis",
        "cruxible.claim.governance",
        "cruxible.claim.history",
        "cruxible.claim.provenance",
    }.issubset({key[0] for key in canonical_facts})
