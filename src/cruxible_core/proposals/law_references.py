"""Cold evaluation lookups for references outside the dependency pin graph.

Keep only canonical paths, identities and named keys. These memberships select
the rows a law must read, without adding any pins or commitments to the graph.
An indexed serving request continues to use its existing SQL selections.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Literal

from cruxible_client.contracts.claim_evidence_attachments import parse_claim_evidence
from cruxible_client.contracts.claim_types import parse_claim_type
from cruxible_client.contracts.persistent import PersistentMap
from cruxible_client.contracts.procedures.windows import CaptureEventWindow
from cruxible_client.contracts.resolution_contracts import parse_resolution_contract
from cruxible_client.contracts.runbooks import parse_runbook
from cruxible_client.contracts.shapes import subject_value_kinds
from cruxible_core.claims.closure import ArtifactDependencyStateV1
from cruxible_core.derived.derived_rows import PathBuckets

ClaimTypeReference = Literal["freeze", "corroboration", "capture", "inverse"]
PathReference = Literal["attachment", "query", "mandate", "runbook", "window"]
_FAMILIES = (
    "claim-types/",
    "claim-evidence/",
    "query-definitions/",
    "procedure-mandates/",
    "runbooks/",
    "resolution-contracts/",
)


def _keys(row: ArtifactDependencyStateV1, tree: Mapping[str, bytes]) -> Iterator[str]:
    path = row.path
    if row.artifact_kind == "claim-type":
        claim_type = parse_claim_type(tree[path], path=path)
        policy = claim_type.admission_policy
        # Freeze considers every accepting type, even one that is retiring.
        if policy.freeze_requirements:
            for kind in claim_type.allowed_subject_kinds:
                yield f"freeze:{kind}"
        for requirement in policy.corroboration_requirements:
            yield f"corroboration:{requirement.query_definition_digest}"
        for rule in claim_type.evidence_admission_policy.rules:
            for contract in rule.capture_contracts:
                yield f"capture:{contract.target.qualified}"
        if claim_type.inverse is not None:
            for kind in subject_value_kinds(claim_type.value):
                yield f"inverse:{kind}"
    elif row.artifact_kind == "claim-evidence":
        yield f"attachment:{parse_claim_evidence(tree[path], path=path).claim.qualified}"
    elif row.artifact_kind == "query-definition":
        yield f"query:{row.artifact_digest}"
    elif row.artifact_kind == "procedure-mandate":
        yield f"mandate:{row.artifact_digest}"
    elif row.artifact_kind == "runbook":
        for procedure in parse_runbook(tree[path], path=path).procedures:
            yield f"runbook:{procedure.qualified}"
    elif row.artifact_kind == "resolution-contract":
        window = parse_resolution_contract(tree[path], path=path).window
        if isinstance(window, CaptureEventWindow):
            yield f"window:{window.event.capture_contract_identity.qualified}"


@dataclass(frozen=True, slots=True)
class LawReferences:
    """Reverse selections for a single tree. Lifecycle is still judged by each law."""

    _sources: PathBuckets = field(default_factory=PathBuckets)
    _keys_by_path: PersistentMap[tuple[str, tuple[str, ...]]] = field(default_factory=PersistentMap)

    def select(self, relation: ClaimTypeReference | PathReference, key: str) -> tuple[str, ...]:
        """Return ClaimType identities for type references, physical paths for other rows."""
        return tuple(sorted(self._sources.get(f"{relation}:{key}", ())))

    def advance(
        self,
        tree: Mapping[str, bytes],
        states: Mapping[str, ArtifactDependencyStateV1],
        changed: Iterable[str],
    ) -> LawReferences:
        sources, keys_by_path = self._sources, self._keys_by_path
        for path in changed:
            if not path.startswith(_FAMILIES):
                continue
            previous = keys_by_path.get(path)
            row = states.get(path)
            name = row.identity.qualified if row and row.artifact_kind == "claim-type" else path
            keys = tuple(sorted(set(_keys(row, tree)))) if row else ()
            if previous == (name, keys):
                continue
            if previous is not None:
                old_name, old_keys = previous
                for key in old_keys:
                    sources = sources.discard(key, old_name)
                keys_by_path = keys_by_path.delete(path)
            if keys:
                for key in keys:
                    sources = sources.add(key, name)
                keys_by_path = keys_by_path.set(path, (name, keys))
        return LawReferences(sources, keys_by_path)
