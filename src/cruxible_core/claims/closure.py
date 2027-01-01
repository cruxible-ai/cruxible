"""Deterministic multi-artifact dependency closure and exact refusal evidence.

Closure is two separable jobs, and this module keeps them separate: *maintaining
the indexes* one evaluation reads about a tree, and *judging* a scope against a
pair of them. The judgement is a pure function of the two indexes and the scope,
so it cannot tell how they were obtained; the indexes can therefore be built
from scratch over a whole tree, or carried forward from the parent generation
and updated for only the members that changed, and the verdict, both refusal
shapes, the per-member proofs, and the committed edge root are identical either
way. The from-scratch build stays the differential oracle the incremental
maintenance is tested against, and stays the only path a cold start can take.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal, cast

from pydantic import BaseModel, ConfigDict, TypeAdapter, field_validator, model_validator

from cruxible_client.contracts.artifacts import (
    ArtifactIdentity,
    ArtifactLifecycle,
    ArtifactPin,
    ArtifactRef,
    parse_artifact_identity,
)
from cruxible_client.contracts.candidates import DependencyProofReference, dependency_proof_order
from cruxible_client.contracts.canonical import (
    ArtifactDigest,
    DependencyEdgeRoot,
    canonical_bytes,
    canonical_list_digest,
    normalize_manifest_paths,
)
from cruxible_client.contracts.captures import (
    CaptureFormatError,
    capture_contract_digest,
    parse_capture_contract,
)
from cruxible_client.contracts.claim_types import (
    ClaimTypeFormatError,
    claim_type_digest,
    parse_claim_type,
)
from cruxible_client.contracts.claims import (
    ClaimArtifact,
    ClaimFormatError,
    claim_artifact_digest,
    parse_claim,
)
from cruxible_client.contracts.content_memo import (
    _REQUEST_CARRIER,
    ValueMemo,
    request_derive,
    seal,
    sealed_derive,
)
from cruxible_client.contracts.dependencies import (
    EXACT_REGISTRY_TARGET_KINDS,
    dependency_follows_name,
    dependency_pins,
    is_frozen_dependency,
)
from cruxible_client.contracts.documents import (
    DocumentArtifactAdapter,
    document_digest,
    parse_document,
)
from cruxible_client.contracts.errors import DocumentFormatError, SubjectFormatError
from cruxible_client.contracts.merkle import (
    DEPENDENCY_EDGE_DOMAINS,
    MerkleTree,
    build_merkle_tree,
    update_merkle_tree,
    verify_merkle_tree,
)
from cruxible_client.contracts.persistent import MapMutation, PersistentMap
from cruxible_client.contracts.procedure_mandates import (
    ProcedureMandateError,
    parse_procedure_mandate_any,
    procedure_mandate_digest,
)
from cruxible_client.contracts.procedures.artifacts import (
    ProcedureFormatError,
    parse_procedure,
    procedure_artifact_digest,
)
from cruxible_client.contracts.procedures.line_specs import (
    LineSpecFormatError,
    line_spec_digest,
    parse_line_spec,
)
from cruxible_client.contracts.providers import ProviderFormatError, parse_provider, provider_digest
from cruxible_client.contracts.query.definitions import (
    QueryDefinitionFormatError,
    parse_query_definition,
    query_definition_digest,
)
from cruxible_client.contracts.semantic import SemanticAddress
from cruxible_client.contracts.subjects import (
    parse_subject,
    subject_digest,
)
from cruxible_core.derived.derived_rows import CanonicalRows, PathBuckets
from cruxible_core.exhaust.promotions import (
    ExhaustPromotionError,
    exhaust_promotion_digest,
    parse_exhaust_promotion,
)


class _StrictClosureModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ArtifactDependencyStateV1(_StrictClosureModel):
    path: str
    artifact_kind: Literal[
        "attestation",
        "document",
        "subject",
        "claim-type",
        "capture-contract",
        "resolution-contract",
        "provider",
        "claim",
        "claim-evidence",
        "procedure",
        "procedure-mandate",
        "line",
        "trigger",
        "note",
        "runbook",
        "source",
        "subject-kind",
        "query-definition",
        "exhaust-promotion",
        "contract",
        "capability",
    ]
    artifact_tag: str
    identity: ArtifactIdentity
    artifact_digest: str
    pins: tuple[ArtifactPin | ArtifactRef, ...]
    lifecycle: ArtifactLifecycle

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        if tuple(normalize_manifest_paths((value,))) != (value,):
            raise ValueError("artifact dependency path must be canonical")
        return value

    @field_validator("artifact_digest")
    @classmethod
    def _digest(cls, value: str) -> str:
        ArtifactDigest.from_tagged(value)
        return value

    @property
    def address(self) -> SemanticAddress:
        return SemanticAddress.whole_artifact(self.path)


def parse_dependency_artifact(
    path: str, content: bytes, *, by_name: bool = False
) -> ArtifactDependencyStateV1 | None:
    """Read exact selected bytes; retain no second global artifact payload cache."""

    # Claim -> ClaimType and Claim -> input Claim authority remain exact under
    # both compiler modes. Share this immutable parse across their callers.
    if path.startswith("claims/"):
        by_name = False

    def derive() -> ArtifactDependencyStateV1 | None:
        value = _parse_dependency_artifact(path, content, by_name=by_name)
        if value is not None and not seal(value):
            raise TypeError("dependency state must be deeply immutable")
        return value

    return request_derive(("core.dependency_state", path, content, by_name), derive)


def _parse_dependency_artifact(
    path: str, content: bytes, *, by_name: bool = False
) -> ArtifactDependencyStateV1 | None:
    """Derive metadata from exact artifact bytes, preserving parser refusals."""

    try:
        if path.startswith("subject-kinds/"):
            from cruxible_client.contracts.subject_kinds import (
                parse_subject_kind,
                subject_kind_digest,
            )

            subject_kind = parse_subject_kind(content, path=path)
            return ArtifactDependencyStateV1(
                path=path,
                artifact_kind="subject-kind",
                artifact_tag=subject_kind.artifact_format,
                identity=subject_kind.identity,
                artifact_digest=subject_kind_digest(subject_kind).tagged,
                pins=(),
                lifecycle=subject_kind.lifecycle,
            )
        if path.startswith("contracts/"):
            from cruxible_client.contracts.shapes import (
                CONTRACT_PIN_ROLE,
                contract_digest,
                parse_contract,
            )

            shape = parse_contract(content, path=path)
            return ArtifactDependencyStateV1(
                path=path,
                artifact_kind="contract",
                artifact_tag=shape.artifact_format,
                identity=shape.identity,
                artifact_digest=contract_digest(shape).tagged,
                pins=tuple(
                    ArtifactPin(
                        role=CONTRACT_PIN_ROLE,
                        target=ref.identity,
                        artifact_digest=ref.digest,
                    )
                    for ref in shape.refs()
                    if ref.digest is not None
                ),
                lifecycle=shape.lifecycle,
            )
        if path.startswith("capabilities/"):
            from cruxible_client.contracts.capabilities import (
                capability_digest,
                parse_capability,
            )
            from cruxible_core.capabilities.artifact import capability_pins

            capability = parse_capability(content, path=path)
            # Exact pins on its two Contracts; the capability law verifies them.
            return ArtifactDependencyStateV1(
                path=path,
                artifact_kind="capability",
                artifact_tag=capability.artifact_format,
                identity=capability.identity,
                artifact_digest=capability_digest(capability).tagged,
                pins=capability_pins(capability),
                lifecycle=capability.lifecycle,
            )
        if path.startswith("notes/"):
            from cruxible_client.contracts.notes import NOTE_PATH_RE, note_digest, parse_note

            if not NOTE_PATH_RE.fullmatch(path):
                # The note member kind claims only its own paths; another path
                # here is refused as unregistered, never parsed as a note.
                return None
            note = parse_note(content, path=path)
            # A note pins nothing: its Subjects are links, judged live by its
            # own law at acceptance, not dependencies a Subject's change moves.
            return ArtifactDependencyStateV1(
                path=path,
                artifact_kind="note",
                artifact_tag=note.artifact_format,
                identity=note.identity,
                artifact_digest=note_digest(note).tagged,
                pins=(),
                lifecycle=note.lifecycle,
            )
        if path.startswith("runbooks/"):
            from cruxible_client.contracts.runbooks import (
                RUNBOOK_PATH_RE,
                parse_runbook,
                runbook_digest,
            )

            if not RUNBOOK_PATH_RE.fullmatch(path):
                return None
            runbook = parse_runbook(content, path=path)
            # A Runbook pins nothing: its Lines are names its law and every run
            # judge live, never dependencies a Line's change moves.
            return ArtifactDependencyStateV1(
                path=path,
                artifact_kind="runbook",
                artifact_tag=runbook.artifact_format,
                identity=runbook.identity,
                artifact_digest=runbook_digest(runbook).tagged,
                pins=(),
                lifecycle=runbook.lifecycle,
            )
        if path.startswith("sources/"):
            from cruxible_client.contracts.sources import (
                SOURCE_PATH_RE,
                parse_source,
                source_digest,
            )

            if not SOURCE_PATH_RE.fullmatch(path):
                return None
            source = parse_source(content, path=path)
            return ArtifactDependencyStateV1(
                path=path,
                artifact_kind="source",
                artifact_tag=source.artifact_format,
                identity=source.identity,
                artifact_digest=source_digest(source).tagged,
                pins=(),
                lifecycle=source.lifecycle,
            )
        if path.startswith("triggers/"):
            from cruxible_client.contracts.triggers import parse_trigger, trigger_digest

            trigger = parse_trigger(content, path=path)
            return ArtifactDependencyStateV1(
                path=path,
                artifact_kind="trigger",
                artifact_tag=trigger.artifact_format,
                identity=trigger.identity,
                artifact_digest=trigger_digest(trigger).tagged,
                pins=dependency_pins(trigger, by_name=by_name),
                lifecycle=trigger.lifecycle,
            )
        if path.startswith("resolution-contracts/"):
            from cruxible_client.contracts.resolution_contracts import (
                parse_resolution_contract,
                resolution_contract_digest,
            )

            resolution = parse_resolution_contract(content, path=path)
            return ArtifactDependencyStateV1(
                path=path,
                artifact_kind="resolution-contract",
                artifact_tag=resolution.artifact_format,
                identity=resolution.identity,
                artifact_digest=resolution_contract_digest(resolution).tagged,
                pins=dependency_pins(resolution, by_name=by_name),
                lifecycle=resolution.lifecycle,
            )
        if path.startswith("attestations/"):
            from cruxible_client.contracts.accepted_attestations import (
                attestation_artifact_digest,
                attestation_identity,
                parse_accepted_attestation,
            )

            value = parse_accepted_attestation(content, path=path)
            return ArtifactDependencyStateV1(
                path=path,
                artifact_kind="attestation",
                artifact_tag=value.tag,
                identity=attestation_identity(value),
                artifact_digest=attestation_artifact_digest(value).tagged,
                pins=(),
                lifecycle=ArtifactLifecycle(),
            )
        if path.startswith("documents/"):
            document = parse_document(content, path=path)
            adapter = DocumentArtifactAdapter(document)
            return ArtifactDependencyStateV1(
                path=path,
                artifact_kind="document",
                artifact_tag=document.tag,
                identity=adapter.identity,
                artifact_digest=document_digest(document).tagged,
                pins=adapter.pins,
                lifecycle=adapter.lifecycle,
            )
        if path.startswith("subjects/"):
            subject = parse_subject(content, path=path)
            return sealed_derive(
                subject,
                ("core.subject_dependency_state", path),
                lambda: ArtifactDependencyStateV1(
                    path=path,
                    artifact_kind="subject",
                    artifact_tag=subject.artifact_format,
                    identity=subject.identity,
                    artifact_digest=subject_digest(subject).tagged,
                    pins=subject.pins,
                    lifecycle=subject.lifecycle,
                ),
            )
        if path.startswith("claim-types/"):
            claim_type = parse_claim_type(content, path=path)
            return ArtifactDependencyStateV1(
                path=path,
                artifact_kind="claim-type",
                artifact_tag=claim_type.artifact_format,
                identity=claim_type.identity,
                artifact_digest=claim_type_digest(claim_type).tagged,
                pins=dependency_pins(claim_type, by_name=by_name),
                lifecycle=claim_type.lifecycle,
            )
        if path.startswith("capture-contracts/"):
            contract = parse_capture_contract(content, path=path)
            return ArtifactDependencyStateV1(
                path=path,
                artifact_kind="capture-contract",
                artifact_tag=contract.artifact_format,
                identity=contract.identity,
                artifact_digest=capture_contract_digest(contract).tagged,
                pins=dependency_pins(contract, by_name=by_name),
                lifecycle=contract.lifecycle,
            )
        if path.startswith("providers/"):
            provider = parse_provider(content, path=path)
            return ArtifactDependencyStateV1(
                path=path,
                artifact_kind="provider",
                artifact_tag=provider.artifact_format,
                identity=provider.identity,
                artifact_digest=provider_digest(provider).tagged,
                pins=dependency_pins(provider, by_name=by_name),
                lifecycle=provider.lifecycle,
            )
        if path.startswith("claim-evidence/"):
            from cruxible_client.contracts.claim_evidence_attachments import (
                CLAIM_EVIDENCE_PATH_RE,
                claim_evidence_digest,
                parse_claim_evidence,
            )

            if not CLAIM_EVIDENCE_PATH_RE.fullmatch(path):
                return None
            attachment = parse_claim_evidence(content, path=path)
            return sealed_derive(
                attachment,
                ("core.claim_evidence_dependency_state", path),
                lambda: ArtifactDependencyStateV1(
                    path=path,
                    artifact_kind="claim-evidence",
                    artifact_tag=attachment.artifact_format,
                    identity=attachment.identity,
                    artifact_digest=claim_evidence_digest(attachment).tagged,
                    pins=attachment.pins,
                    lifecycle=attachment.lifecycle,
                ),
            )
        if path.startswith("claims/"):
            claim = parse_claim(content, path=path)
            return sealed_derive(
                claim,
                ("core.claim_dependency_state", path),
                lambda: ArtifactDependencyStateV1(
                    path=path,
                    artifact_kind="claim",
                    artifact_tag=claim.artifact_format,
                    identity=claim.identity,
                    artifact_digest=claim_artifact_digest(claim).tagged,
                    pins=claim.pins,
                    lifecycle=claim.lifecycle,
                ),
            )
        if path.startswith("procedures/"):
            procedure = parse_procedure(content, path=path)
            return ArtifactDependencyStateV1(
                path=path,
                artifact_kind="procedure",
                artifact_tag=procedure.artifact_format,
                identity=procedure.identity,
                artifact_digest=procedure_artifact_digest(procedure).tagged,
                pins=dependency_pins(procedure, by_name=by_name),
                lifecycle=procedure.lifecycle,
            )
        if path.startswith("procedure-mandates/"):
            procedure_mandate = parse_procedure_mandate_any(content, path=path)
            return ArtifactDependencyStateV1(
                path=path,
                artifact_kind="procedure-mandate",
                artifact_tag=procedure_mandate.artifact_format,
                identity=procedure_mandate.identity,
                artifact_digest=procedure_mandate_digest(procedure_mandate).tagged,
                pins=procedure_mandate.pins,
                lifecycle=procedure_mandate.lifecycle,
            )
        if path.startswith("lines/"):
            line = parse_line_spec(content, path=path)
            return ArtifactDependencyStateV1(
                path=path,
                artifact_kind="line",
                artifact_tag=line.artifact_format,
                identity=line.identity,
                artifact_digest=line_spec_digest(line).tagged,
                pins=dependency_pins(line, by_name=by_name),
                lifecycle=line.lifecycle,
            )
        if path.startswith("query-definitions/"):
            query = parse_query_definition(content, path=path)
            return ArtifactDependencyStateV1(
                path=path,
                artifact_kind="query-definition",
                artifact_tag=query.artifact_format,
                identity=query.identity,
                artifact_digest=query_definition_digest(query).tagged,
                pins=dependency_pins(query, by_name=by_name),
                lifecycle=query.lifecycle,
            )
        if path.startswith("exhaust-promotions/"):
            promotion = parse_exhaust_promotion(content, path=path)
            return ArtifactDependencyStateV1(
                path=path,
                artifact_kind="exhaust-promotion",
                artifact_tag=promotion.artifact_format,
                identity=promotion.identity,
                artifact_digest=exhaust_promotion_digest(promotion),
                pins=promotion.pins,
                lifecycle=promotion.lifecycle,
            )
    except (
        CaptureFormatError,
        ClaimFormatError,
        DocumentFormatError,
        ProviderFormatError,
        SubjectFormatError,
        ClaimTypeFormatError,
        ProcedureFormatError,
        ProcedureMandateError,
        LineSpecFormatError,
        QueryDefinitionFormatError,
        ExhaustPromotionError,
    ):
        raise
    return None


def dependency_artifacts(
    tree: Mapping[str, bytes],
    *,
    by_name: bool = False,
) -> tuple[ArtifactDependencyStateV1, ...]:
    items = tuple(
        parsed
        for path in sorted(tree, key=lambda item: item.encode("utf-8"))
        if (parsed := parse_dependency_artifact(path, tree[path], by_name=by_name)) is not None
    )
    identities = tuple(item.identity.qualified for item in items)
    if len(identities) != len(set(identities)):
        raise ValueError("candidate tree contains a duplicate semantic artifact identity")
    return items


class UnresolvedArtifactPinV1(_StrictClosureModel):
    source_path: str
    source_artifact_digest: str
    target_identity: ArtifactIdentity
    expected_target_digest: str | None
    pin_role: str
    reason: Literal["missing_or_digest_mismatch", "live_source_targets_retired"]


class IncompleteClosureItemV1(_StrictClosureModel):
    path: str
    address: SemanticAddress
    current_artifact_digest: str
    triggering_dependency_path: str
    triggering_dependency_digest: str
    dependency_edge_role: str
    permitted_dispositions: tuple[Literal["successor", "retire", "invalidation"], ...]

    @field_validator("current_artifact_digest", "triggering_dependency_digest")
    @classmethod
    def _digest(cls, value: str) -> str:
        ArtifactDigest.from_tagged(value)
        return value


class MemberDependencyProofsV1(_StrictClosureModel):
    path: str
    proof_refs: tuple[DependencyProofReference, ...]


DEPENDENCY_EDGE_SET_DOMAIN: Final = "playbill-depgraph-edges-v1"


def dependency_edge_members(
    edges: Sequence[DependencyProofReference],
) -> dict[str, str]:
    """Group edges by source member and digest each member's outgoing edge set.

    Only members that actually have outgoing edges become leaves, which is what
    keeps the tree proportional to the dependency structure rather than to the
    instance. Ordering inside a member is canonical and duplicates are preserved
    exactly as the flat `playbill-dependency-graph-v2` edge list preserved them,
    so the two commitments read the same edge set and only its shape differs.

    The source path is not repeated inside the member digest: every edge already
    carries `source_path`, and the trie leaf binds the path itself, exactly as
    the manifest merkle binds a member's path at its leaf rather than inside its
    content digest.
    """

    # Each edge is encoded once: its canonical bytes are both its sort key and,
    # composed in order, its member's preimage.
    grouped: dict[str, list[bytes]] = {}
    for encoded, edge in sorted(
        ((dependency_proof_order(edge), edge) for edge in edges), key=lambda pair: pair[0]
    ):
        grouped.setdefault(edge.source_path, []).append(encoded)
    return {
        path: canonical_list_digest(DEPENDENCY_EDGE_SET_DOMAIN, "edges", entries)
        for path, entries in grouped.items()
    }


def build_dependency_edge_tree(
    edges: Sequence[DependencyProofReference],
) -> MerkleTree[DependencyEdgeRoot]:
    """Build the `playbill-dependency-graph-v3` trie over one tree's edge set."""

    return build_merkle_tree(dependency_edge_members(edges), domains=DEPENDENCY_EDGE_DOMAINS)


def update_dependency_edge_tree(
    tree: MerkleTree[DependencyEdgeRoot],
    *,
    updated: Mapping[str, Sequence[DependencyProofReference]] | None = None,
    removed: Sequence[str] | None = None,
) -> MerkleTree[DependencyEdgeRoot]:
    """Re-digest only the named members' edge sets and the nodes above them.

    `updated` maps a member path to its complete new outgoing edge set, and
    `removed` names members that left the tree entirely. A member with no
    outgoing edges has no leaf, so updating one to an empty edge set drops its
    leaf, and doing so to a member that never had one is the no-op it describes
    -- unlike `removed`, which still refuses to name a member that is not there.
    The result is the tree `build_dependency_edge_tree` would have built from the
    whole post-change edge set.
    """

    members: dict[str, str] = {}
    dropped = list(removed or ())
    for path, member_edges in (updated or {}).items():
        digests = dependency_edge_members(member_edges)
        if not digests:
            existing = tree.nodes.get(path)
            if existing is not None and existing.is_leaf:
                dropped.append(path)
            continue
        if set(digests) != {path}:
            raise ValueError(f"dependency edge update names edges outside {path!r}")
        members[path] = digests[path]
    return update_merkle_tree(tree, updated=members, removed=dropped)


def dependency_edge_root(
    edges: Sequence[DependencyProofReference],
) -> DependencyEdgeRoot:
    """Return the tagged v3 edge-set root, defined even for an edgeless tree."""

    return build_dependency_edge_tree(edges).root


def verify_dependency_edge_root(
    edges: Sequence[DependencyProofReference],
    *,
    claimed_root: str,
) -> MerkleTree[DependencyEdgeRoot]:
    """Rebuild the edge trie and refuse unless the claimed root reproduces."""

    return verify_merkle_tree(
        dependency_edge_members(edges),
        claimed_root=claimed_root,
        domains=DEPENDENCY_EDGE_DOMAINS,
    )


def _verify_closure_shape(evaluation: "ClosureEvaluationV3") -> None:
    """Check the verdict/evidence/scope agreement of one closure evaluation."""

    refused = bool(evaluation.missing_dependents or evaluation.unresolved_pins)
    if (evaluation.verdict == "refused") != refused:
        raise ValueError("closure verdict must agree with exact refusal evidence")
    if tuple(item.path for item in evaluation.member_dependency_proofs) != evaluation.paths:
        raise ValueError("closure member proof paths differ from complete scope")


def _proofs_for(
    member_dependency_proofs: tuple[MemberDependencyProofsV1, ...],
    path: str,
) -> tuple[DependencyProofReference, ...]:
    for item in member_dependency_proofs:
        if item.path == path:
            return item.proof_refs
    raise KeyError(path)


class ClosureEvaluationV3(_StrictClosureModel):
    """One closure judgement, committing to the candidate tree's merkle edge root."""

    tag: Literal["playbill-closure-evaluation-v3"] = "playbill-closure-evaluation-v3"
    verdict: Literal["complete", "refused"]
    paths: tuple[str, ...]
    dependency_edge_root: str
    member_dependency_proofs: tuple[MemberDependencyProofsV1, ...]
    missing_dependents: tuple[IncompleteClosureItemV1, ...] = ()
    unresolved_pins: tuple[UnresolvedArtifactPinV1, ...] = ()

    @field_validator("dependency_edge_root")
    @classmethod
    def _edge_root(cls, value: str) -> str:
        DependencyEdgeRoot.from_tagged(value)
        return value

    @model_validator(mode="after")
    def _shape(self) -> "ClosureEvaluationV3":
        _verify_closure_shape(self)
        return self

    def proofs_for(self, path: str) -> tuple[DependencyProofReference, ...]:
        return _proofs_for(self.member_dependency_proofs, path)


DEFERRED_PIN_TARGET_KINDS: Final = EXACT_REGISTRY_TARGET_KINDS | {"Contract", "QueryDefinition"}
"""Pin target kinds whose referent has no ledger artifact envelope yet.

These component families are exact compiler/policy-registry pins, or
content-addressed receipt manifests, until a later batch gives them ledger
artifact envelopes. Their owning law verifies the role-named digest; this
exception is never a name lookup and never permits a missing Cruxible artifact
kind such as Procedure, ClaimType, or Provider.

A QueryDefinition ledger envelope exists from PC-F slice 1, so a
QueryDefinition's own ClaimType pins already close exactly here. Referent-side
resolution of a Procedure/LineSpec role='query' pin stays deferred to the PC-F
engine slice that re-authors those Procedures against real accepted
QueryDefinitions; resolving it earlier would only refuse placeholder pins that
no accepted query yet backs.
"""


PROVENANCE_PIN_ROLES: Final = frozenset(
    {
        ("claim", "based-on"),
        ("claim", "capture-contract"),
        ("claim", "line"),
        ("claim", "procedure"),
        ("claim", "provider"),
        ("claim-evidence", "capture-contract"),
        ("claim-evidence", "line"),
        ("claim-evidence", "procedure"),
        ("claim-evidence", "provider"),
    }
)
"""(source kind, pin role) pairs that record history rather than require a version.

A Claim pins the exact CaptureContract version each backing Capture used, and
the exact producer (Line, Procedure, provider build) versions that made them.
A ``based-on`` pin (compiler revision 74) records the exact version of a Claim a
judgment rested on: the target moving or retiring leaves the judgment live and
surfaces it in ``next`` as ``claim_dependency_stale`` instead of carrying or
retiring it.
Those pins are provenance: the Claim law verifies them against accepted
history, and the target moving on to a successor -- or retiring -- never obliges
the Claim to move with it (F08). The edge still exists while its target version is live, so proofs
and the committed edge root are unchanged; closure only never demands anything
of it.
"""


def is_provenance_pin(source_kind: str, pin_role: str) -> bool:
    return (source_kind, pin_role) in PROVENANCE_PIN_ROLES


def _sorted_edges(
    edges: Iterable[DependencyProofReference],
) -> tuple[DependencyProofReference, ...]:
    return tuple(sorted(edges, key=dependency_proof_order))


_PROOFS: ValueMemo[DependencyProofReference] = ValueMemo(capacity=8192)


def dependency_proof(
    *,
    source_path: str,
    source_artifact_digest: str,
    target_path: str,
    target_artifact_digest: str,
    pin_role: str,
) -> DependencyProofReference:
    """Build an immutable edge once per complete content key, across requests."""
    key = (
        source_path,
        source_artifact_digest,
        target_path,
        target_artifact_digest,
        pin_role,
    )

    def build() -> DependencyProofReference:
        proof = DependencyProofReference(
            source_path=source_path,
            source_artifact_digest=source_artifact_digest,
            target_path=target_path,
            target_artifact_digest=target_artifact_digest,
            pin_role=pin_role,
        )
        if not seal(proof):
            raise TypeError("dependency proof must be deeply immutable")
        return proof

    return request_derive(
        ("core.dependency_proof", *key),
        lambda: (
            build()
            if _REQUEST_CARRIER.get() is None or sum(map(len, key)) > 8192
            else _PROOFS.derive(key, build)
        ),
    )


def _outgoing_edges(
    source: ArtifactDependencyStateV1,
    *,
    states: Mapping[str, ArtifactDependencyStateV1],
    paths_by_identity: Mapping[str, str],
    by_name: bool = False,
) -> tuple[DependencyProofReference, ...]:
    """Resolve one member's outgoing edges against the tree it belongs to."""

    edges: list[DependencyProofReference] = []
    for pin in source.pins:
        target_path = paths_by_identity.get(pin.target.qualified)
        target = None if target_path is None else states[target_path]
        if target is None or (
            isinstance(pin, ArtifactPin)
            and (not by_name or is_frozen_dependency(source.artifact_kind, pin.role))
            and target.artifact_digest != pin.artifact_digest
        ):
            continue
        edges.append(
            dependency_proof(
                source_path=source.path,
                source_artifact_digest=source.artifact_digest,
                target_path=target.path,
                target_artifact_digest=target.artifact_digest,
                pin_role=pin.role,
            )
        )
    return _sorted_edges(edges)


def _edges(
    artifacts: tuple[ArtifactDependencyStateV1, ...],
    *,
    by_name: bool = False,
) -> tuple[DependencyProofReference, ...]:
    """Resolve one whole tree's edge set from scratch: the differential oracle."""

    states = {item.path: item for item in artifacts}
    paths_by_identity = {item.identity.qualified: item.path for item in artifacts}
    return _sorted_edges(
        edge
        for source in artifacts
        for edge in _outgoing_edges(
            source,
            states=states,
            paths_by_identity=paths_by_identity,
            by_name=by_name,
        )
    )


def _unresolved_pins_for(
    source: ArtifactDependencyStateV1,
    *,
    states: Mapping[str, ArtifactDependencyStateV1],
    paths_by_identity: Mapping[str, str],
    by_name: bool = False,
) -> tuple[UnresolvedArtifactPinV1, ...]:
    """Classify one scoped member's own pins; reads nothing outside its pin list."""

    missing: list[UnresolvedArtifactPinV1] = []
    for pin in source.pins:
        # The Trigger law owns target-Line presence/liveness and its typed
        # refusal. Keep the edge for retirement/closure proofs; let that law
        # judge a newly authored Trigger instead of masking its repair here.
        if (
            by_name
            and source.artifact_kind == "trigger"
            and isinstance(pin, ArtifactRef)
            and pin.target.kind == "Line"
            and pin.role == "line"
        ):
            continue
        if pin.target.kind in DEFERRED_PIN_TARGET_KINDS and (
            pin.target.kind != "QueryDefinition" or not by_name
        ):
            if not by_name or isinstance(pin, ArtifactPin) or pin.target.kind == "Contract":
                continue
            # Registry material has no accepted head. Only an exact stored pin
            # can name it; a new name reference must be refused as unresolved.
        if is_provenance_pin(source.artifact_kind, pin.role):
            continue
        target_path = paths_by_identity.get(pin.target.qualified)
        target = None if target_path is None else states[target_path]
        reason: Literal["missing_or_digest_mismatch", "live_source_targets_retired"] | None = None
        if target is None or (
            isinstance(pin, ArtifactPin)
            and (not by_name or is_frozen_dependency(source.artifact_kind, pin.role))
            and target.artifact_digest != pin.artifact_digest
        ):
            reason = "missing_or_digest_mismatch"
        elif source.lifecycle.state == "live" and target.lifecycle.state == "retired":
            reason = "live_source_targets_retired"
        if reason is not None:
            missing.append(
                UnresolvedArtifactPinV1(
                    source_path=source.path,
                    source_artifact_digest=source.artifact_digest,
                    target_identity=pin.target,
                    expected_target_digest=getattr(pin, "artifact_digest", None),
                    pin_role=pin.role,
                    reason=reason,
                )
            )
    return tuple(missing)


_DUPLICATE_IDENTITY = "candidate tree contains a duplicate semantic artifact identity"


@dataclass(frozen=True)
class DependencyIndexV1:
    """Everything closure judging reads about one tree, in maintainable form.

    Nothing here is a commitment and nothing here is believed: every field is
    derived from the exact member bytes of the tree it describes, either by the
    from-scratch build or by applying one change set to an index that was. The
    reverse maps exist so that a judgement whose scope names a handful of members
    reads a handful of entries instead of walking the whole edge set.
    """

    states: Mapping[str, ArtifactDependencyStateV1]
    paths_by_identity: Mapping[str, str]
    sources_by_pinned_identity: Mapping[str, frozenset[str]]
    edges_by_source: Mapping[str, tuple[DependencyProofReference, ...]]
    edges_by_target: Mapping[str, tuple[DependencyProofReference, ...]]
    edge_tree: MerkleTree[DependencyEdgeRoot]
    by_name: bool = False

    @property
    def edge_root(self) -> DependencyEdgeRoot:
        return self.edge_tree.root

    def edges(self) -> tuple[DependencyProofReference, ...]:
        """Return the whole edge set, which only the flat v2 digest still needs."""

        return _sorted_edges(edge for edges in self.edges_by_source.values() for edge in edges)

    def touching(self, path: str) -> Iterable[DependencyProofReference]:
        return (*self.edges_by_source.get(path, ()), *self.edges_by_target.get(path, ()))


class SelectedReverseNeighbors:
    """One tree's reverse-pin neighbors over its selected rows, open until closed.

    The accepted rows plus, for a staged tree, one overlay of its edits: building
    the overlay loads and parses every edit, so a caller walking many closures
    over one fixed tree holds one of these rather than one per walk.
    """

    def __init__(self, base: Any, selected: Any) -> None:
        self._base = base
        self._selected = selected

    def __call__(
        self, identity: str
    ) -> tuple[tuple[ArtifactDependencyStateV1, tuple[str, ...]], ...]:
        return cast(
            tuple[tuple[ArtifactDependencyStateV1, tuple[str, ...]], ...],
            self._selected.reverse_neighbors(identity),
        )

    def close(self) -> None:
        self._base.close()


def selected_reverse_neighbors(tree: Mapping[str, bytes]) -> SelectedReverseNeighbors | None:
    """The selected-rows neighbors of an instance-bound tree; None for a cold tree."""

    from cruxible_core.derived.derived_state import CandidateTree, SnapshotTree
    from cruxible_core.indexes.evaluated_state import EvaluationRows

    snapshot = tree.snapshot() if isinstance(tree, CandidateTree) else tree
    if not isinstance(snapshot, SnapshotTree) or snapshot._accepted_reader is None:
        return None
    base = EvaluationRows(snapshot._accepted_reader())
    try:
        selected = base if snapshot._parent is None else base.overlay(snapshot._edits)
    except BaseException:
        base.close()
        raise
    return SelectedReverseNeighbors(base, selected)


@dataclass(frozen=True)
class ReversePinClosureItem:
    """One member reached by a complete deterministic reverse-pin walk."""

    state: ArtifactDependencyStateV1
    triggering_identity: ArtifactIdentity
    dependency_edge_roles: tuple[str, ...]


def reverse_pin_closure(
    tree: Mapping[str, bytes],
    *,
    root: ArtifactIdentity,
    include: Callable[[ArtifactDependencyStateV1], bool],
    claim_identity_by_digest: Mapping[str, ArtifactIdentity] | None = None,
    resolve_claim_digest: Callable[[str], ArtifactIdentity | None] | None = None,
    by_name: bool = False,
    selected: SelectedReverseNeighbors | None = None,
) -> tuple[ReversePinClosureItem, ...]:
    """Return the complete included reverse-dependency closure of ``root``.

    Claim dependencies have two accepted representations: ordinary Claim-target
    pins and historical ``backing.input_claim_digests``. The optional digest
    index joins the latter back to lineage identity without rewriting their
    historical bytes. A resolver can instead fetch only the missing input
    digests through a cutoff-bound history index. Current Claim digests are
    always indexed locally.

    Inclusion controls both membership and traversal. That is deliberate: a
    mutation operation may only walk through artifact families it can
    disposition, and must refuse an included unsupported family rather than
    silently discover dependencies beyond an excluded member.
    """

    if selected is not None:
        return _walk_reverse_pin_closure(root, include, selected, by_name=by_name)

    owned = selected_reverse_neighbors(tree)
    if owned is not None:
        try:
            return _walk_reverse_pin_closure(root, include, owned, by_name=by_name)
        finally:
            owned.close()

    index = build_dependency_index(tree)
    digest_identities = dict(claim_identity_by_digest or {})
    claims_by_path: dict[str, ClaimArtifact] = {}
    for path, state in index.states.items():
        if state.artifact_kind != "claim":
            continue
        claim = parse_claim(tree[path], path=path)
        claims_by_path[path] = claim
        digest_identities[state.artifact_digest] = state.identity
    input_sources: dict[str, set[str]] = {}
    for path, claim in claims_by_path.items():
        for digest in claim.backing.input_claim_digests:
            identity = digest_identities.get(digest)
            if identity is None and resolve_claim_digest is not None:
                identity = resolve_claim_digest(digest)
                if identity is not None:
                    digest_identities[digest] = identity
            if identity is not None:
                input_sources.setdefault(identity.qualified, set()).add(path)

    def neighbors(triggering: str) -> tuple[tuple[ArtifactDependencyStateV1, tuple[str, ...]], ...]:
        values = []
        dependent_paths = {
            *index.sources_by_pinned_identity.get(triggering, frozenset()),
            *input_sources.get(triggering, set()),
        }
        for path in sorted(dependent_paths, key=lambda item: item.encode("utf-8")):
            state = index.states[path]
            roles_set = {pin.role for pin in state.pins if pin.target.qualified == triggering}
            dependent_claim = claims_by_path.get(path)
            if dependent_claim is not None and any(
                (identity := digest_identities.get(digest)) is not None
                and identity.qualified == triggering
                for digest in dependent_claim.backing.input_claim_digests
            ):
                roles_set.add("backing-input")
            values.append((state, tuple(sorted(roles_set, key=lambda item: item.encode("utf-8")))))
        return tuple(values)

    return _walk_reverse_pin_closure(root, include, neighbors, by_name=by_name)


def _walk_reverse_pin_closure(
    root: ArtifactIdentity,
    include: Callable[[ArtifactDependencyStateV1], bool],
    neighbors: Callable[[str], tuple[tuple[ArtifactDependencyStateV1, tuple[str, ...]], ...]],
    *,
    by_name: bool = False,
) -> tuple[ReversePinClosureItem, ...]:
    """One deterministic BFS; excluded nodes are traversal boundaries.

    An excluded node is never inspected: exclusion is judged before its edge
    roles, so a node's rows matter only once it could join the closure. (A
    retirement stage walks one tree with earlier members' retirements excluded
    by identity; their re-derived rows must not decide what the walk refuses.)
    """
    pending = deque((root.qualified,))
    seen_identities = {root.qualified}
    inventory = {}
    while pending:
        triggering = pending.popleft()
        for state, all_roles in neighbors(triggering):
            if not include(state):
                continue
            if not all_roles:
                raise ValueError("reverse-pin index lacks an exact dependency edge")
            # Provenance is never a dependency: a Claim that only records which
            # version of the triggering artifact its evidence used is not reached.
            roles = tuple(
                role
                for role in all_roles
                if not is_provenance_pin(state.artifact_kind, role)
                and not (
                    by_name
                    and dependency_follows_name(
                        state.artifact_kind, state.pins, parse_artifact_identity(triggering), role
                    )
                )
            )
            if not roles:
                continue
            if state.identity.qualified in seen_identities:
                continue
            inventory[state.identity.qualified] = ReversePinClosureItem(
                state=state,
                triggering_identity=parse_artifact_identity(triggering),
                dependency_edge_roles=roles,
            )
            seen_identities.add(state.identity.qualified)
            pending.append(state.identity.qualified)
    return tuple(
        inventory[identity] for identity in sorted(inventory, key=lambda item: item.encode("utf-8"))
    )


def _pin_sources(
    artifacts: Iterable[ArtifactDependencyStateV1],
) -> dict[str, set[str]]:
    sources: dict[str, set[str]] = {}
    for item in artifacts:
        for pin in item.pins:
            sources.setdefault(pin.target.qualified, set()).add(item.path)
    return sources


def _grouped_edges(
    edges: Iterable[DependencyProofReference],
    *,
    key: str,
) -> dict[str, tuple[DependencyProofReference, ...]]:
    grouped: dict[str, list[DependencyProofReference]] = {}
    for edge in edges:
        grouped.setdefault(getattr(edge, key), []).append(edge)
    return {path: _sorted_edges(items) for path, items in grouped.items()}


_EDGE_ROWS = TypeAdapter(tuple[DependencyProofReference, ...])


def _encode_state(value: ArtifactDependencyStateV1) -> bytes:
    return canonical_bytes(value.model_dump(mode="json"))


def _encode_edges(value: tuple[DependencyProofReference, ...]) -> bytes:
    # A list's canonical encoding is its items' joined in order.
    return b"[" + b",".join(dependency_proof_order(edge) for edge in value) + b"]"


def _state_rows(
    values: Mapping[str, ArtifactDependencyStateV1],
) -> CanonicalRows[ArtifactDependencyStateV1]:
    if isinstance(values, CanonicalRows):
        return values
    return CanonicalRows.build(
        values, encode=_encode_state, decode=ArtifactDependencyStateV1.model_validate_json
    )


def _edge_rows(
    values: Mapping[str, tuple[DependencyProofReference, ...]],
) -> CanonicalRows[tuple[DependencyProofReference, ...]]:
    if isinstance(values, CanonicalRows):
        return values
    return CanonicalRows.build(values, encode=_encode_edges, decode=_EDGE_ROWS.validate_json)


@dataclass(frozen=True, slots=True, eq=False)
class _IncomingEdges(Mapping[str, tuple[DependencyProofReference, ...]]):
    """Read one target's resolved edges from the same immutable source rows.

    Adding a Claim changes its outgoing edges. Rebuilding the entire incoming
    row of its ClaimType or CaptureContract would decode every sibling Claim.
    Reverse pins also include unresolved pins, so filter by exact target path
    and preserve multiplicity and canonical order just like the cold grouping.
    """

    states: Mapping[str, ArtifactDependencyStateV1]
    pin_sources: PathBuckets
    outgoing: Mapping[str, tuple[DependencyProofReference, ...]]

    def __getitem__(self, path: str) -> tuple[DependencyProofReference, ...]:
        identity = self.states[path].identity.qualified
        incoming = _sorted_edges(
            edge
            for source in self.pin_sources.get(identity, ())
            for edge in self.outgoing.get(source, ())
            if edge.target_path == path
        )
        if not incoming:
            raise KeyError(path)
        return incoming

    def __iter__(self) -> Iterator[str]:
        # Only an explicit inventory needs all targets. Pin-only buckets with
        # no resolved edge must be absent from this mapping.
        return iter(sorted({edge.target_path for row in self.outgoing.values() for edge in row}))

    def __len__(self) -> int:
        return sum(1 for _ in self)


def build_dependency_index(
    tree: Mapping[str, bytes], *, by_name: bool = False
) -> DependencyIndexV1:
    """Build one tree's complete dependency index by parsing every member.

    This is the cold path, and the oracle every incremental result is compared
    against. A cold start -- genesis, an ad-hoc replay window, a checkpoint seed,
    or settlement, which holds no cross-call state at all -- takes it.
    """

    artifacts = dependency_artifacts(tree, by_name=by_name)
    edges = _edges(artifacts, by_name=by_name)
    return DependencyIndexV1(
        states=_state_rows({item.path: item for item in artifacts}),
        paths_by_identity=PersistentMap({item.identity.qualified: item.path for item in artifacts}),
        sources_by_pinned_identity=PathBuckets.build(_pin_sources(artifacts)),
        edges_by_source=_edge_rows(_grouped_edges(edges, key="source_path")),
        edges_by_target=_edge_rows(_grouped_edges(edges, key="target_path")),
        edge_tree=build_dependency_edge_tree(edges),
        by_name=by_name,
    )


def update_dependency_index(
    index: DependencyIndexV1,
    *,
    tree: Mapping[str, bytes],
    changed: Iterable[str],
) -> DependencyIndexV1:
    """Apply one change set, parsing and re-resolving only what actually moved.

    `changed` names every member whose exact bytes differ from the tree `index`
    describes, in either direction. Only those members are parsed. An edge is
    re-resolved when its source's pins changed *or* when the resolution of an
    identity it reads changed, which the carried reverse map finds without
    touching an unrelated member. The result is what `build_dependency_index`
    would have returned for `tree`.
    """

    touched_set = set(changed)
    touched = sorted(touched_set)
    states = _state_rows(index.states).mutate()
    paths_by_identity = MapMutation(index.paths_by_identity)
    pin_sources = PathBuckets.build(index.sources_by_pinned_identity)
    touched_identities: set[str] = set()

    for path in touched:
        previous = states.pop(path, None)
        if previous is not None:
            touched_identities.add(previous.identity.qualified)
            if paths_by_identity.get(previous.identity.qualified) == path:
                del paths_by_identity[previous.identity.qualified]
            for pin in previous.pins:
                pin_sources = pin_sources.discard(pin.target.qualified, path)

    for path in touched:
        content = tree.get(path)
        if content is None:
            continue
        parsed = parse_dependency_artifact(path, content, by_name=index.by_name)
        if parsed is None:
            continue
        identity = parsed.identity.qualified
        if paths_by_identity.get(identity, path) != path:
            raise ValueError(_DUPLICATE_IDENTITY)
        states[path] = parsed
        paths_by_identity[identity] = path
        touched_identities.add(identity)
        for pin in parsed.pins:
            pin_sources = pin_sources.add(pin.target.qualified, path)

    # Every touched member is re-resolved, including one that left the tree: its
    # own outgoing edges leave with it, and nothing else in the change set is
    # obliged to mention them.
    affected = set(touched)
    for identity in touched_identities:
        # Only touched sources can have left this bucket. They are already
        # included, so one lookup of the final bucket covers both versions.
        affected.update(pin_sources.get(identity, ()))
    affected = {path for path in affected if path in states or path in touched_set}

    edges_by_source = _edge_rows(index.edges_by_source).mutate()
    updates: dict[str, tuple[DependencyProofReference, ...]] = {}
    for path in sorted(affected):
        state = states.get(path)
        resolved = (
            ()
            if state is None
            else _outgoing_edges(
                state, states=states, paths_by_identity=paths_by_identity, by_name=index.by_name
            )
        )
        updates[path] = resolved
        if resolved:
            edges_by_source[path] = resolved
        else:
            edges_by_source.pop(path, None)

    state_rows = states.finish()
    outgoing = edges_by_source.finish()
    return DependencyIndexV1(
        states=state_rows,
        paths_by_identity=paths_by_identity.finish(),
        sources_by_pinned_identity=pin_sources,
        edges_by_source=outgoing,
        edges_by_target=_IncomingEdges(state_rows, pin_sources, outgoing),
        edge_tree=update_dependency_edge_tree(index.edge_tree, updated=updates),
        by_name=index.by_name,
    )


@dataclass(frozen=True)
class _ClosureFacts:
    """Everything one closure evaluation determines, before any version speaks.

    The reverse-dependency walk, the pin resolution, and the per-member proof
    assembly are one algorithm; v2 and v3 differ only in how they commit to the
    edges it read. Keeping the facts in one place is what makes the succession a
    change of commitment rather than a second closure implementation.
    """

    scope: tuple[str, ...]
    parent: DependencyIndexV1
    candidate: DependencyIndexV1
    missing_dependents: tuple[IncompleteClosureItemV1, ...]
    unresolved_pins: tuple[UnresolvedArtifactPinV1, ...]
    member_dependency_proofs: tuple[MemberDependencyProofsV1, ...]

    @property
    def verdict(self) -> Literal["complete", "refused"]:
        return "refused" if self.missing_dependents or self.unresolved_pins else "complete"


def judge_dependency_closure(
    *,
    parent: DependencyIndexV1,
    candidate: DependencyIndexV1,
    scope: tuple[str, ...],
    by_name: bool = False,
    deduplicate_proofs: bool = False,
) -> _ClosureFacts:
    """Judge one scope against two indexes; reads only the scope's own neighbourhood.

    This is the whole closure law. It is a pure function of its arguments, so an
    index carried forward from the parent generation and an index built from
    scratch over the same tree are indistinguishable to it -- which is exactly
    what makes the incremental maintenance safe to believe.
    """

    if tuple(normalize_manifest_paths(scope)) != scope or not scope:
        raise ValueError("closure scope must be nonempty, sorted, and unique")
    scope_set = set(scope)
    missing: list[IncompleteClosureItemV1] = []
    for changed_path in scope:
        changed = parent.states.get(changed_path)
        if changed is None:
            continue
        for edge in parent.edges_by_target.get(changed_path, ()):
            if edge.source_path in scope_set:
                continue
            dependent = parent.states[edge.source_path]
            if dependent.lifecycle.state != "live":
                continue
            if is_provenance_pin(dependent.artifact_kind, edge.pin_role) or (
                by_name
                and dependency_follows_name(
                    dependent.artifact_kind, dependent.pins, changed.identity, edge.pin_role
                )
            ):
                continue
            missing.append(
                IncompleteClosureItemV1(
                    path=dependent.path,
                    address=dependent.address,
                    current_artifact_digest=dependent.artifact_digest,
                    triggering_dependency_path=changed.path,
                    triggering_dependency_digest=changed.artifact_digest,
                    dependency_edge_role=edge.pin_role,
                    permitted_dispositions=("invalidation", "retire", "successor"),
                )
            )
    unresolved: list[UnresolvedArtifactPinV1] = []
    proofs: list[MemberDependencyProofsV1] = []
    for path in scope:
        source = candidate.states.get(path)
        if source is not None:
            unresolved.extend(
                _unresolved_pins_for(
                    source,
                    states=candidate.states,
                    paths_by_identity=candidate.paths_by_identity,
                    by_name=by_name,
                )
            )
        touching = {*parent.touching(path), *candidate.touching(path)}
        if deduplicate_proofs:
            # Canonical single-owner assignment across the scope: every edge
            # touching ``scope`` appears on ``source_path`` when the source is
            # in scope, otherwise on ``target_path``. The union across all
            # members is identical to v3, with zero cross-member duplication.
            proof_refs = _sorted_edges(
                edge
                for edge in touching
                if edge.source_path == path or edge.source_path not in scope_set
            )
        else:
            proof_refs = _sorted_edges(touching)
        proofs.append(
            MemberDependencyProofsV1(
                path=path,
                proof_refs=proof_refs,
            )
        )
    return _ClosureFacts(
        scope=scope,
        parent=parent,
        candidate=candidate,
        missing_dependents=tuple(
            sorted(missing, key=lambda item: canonical_bytes(item.model_dump(mode="json")))
        ),
        unresolved_pins=tuple(
            sorted(unresolved, key=lambda item: canonical_bytes(item.model_dump(mode="json")))
        ),
        member_dependency_proofs=tuple(proofs),
    )


def _closure_facts(
    *,
    parent_tree: Mapping[str, bytes],
    candidate_tree: Mapping[str, bytes],
    scope: tuple[str, ...],
) -> _ClosureFacts:
    """Judge one scope over two indexes built from scratch: the cold path.

    Production settlement and replay both resolve dependency pins by name
    (``by_name=True``, see ``proposals.py``'s ``judge_dependency_closure``
    calls): an unpinned reference follows the current artifact under its
    name rather than the exact artifact the pin last recorded. A cold
    evaluation that defaulted to ``by_name=False`` would judge a name-
    following dependency as missing when the served evaluator judges it
    complete, so the two paths must share this interpretation exactly.
    """

    return judge_dependency_closure(
        parent=build_dependency_index(parent_tree, by_name=True),
        candidate=build_dependency_index(candidate_tree, by_name=True),
        scope=scope,
        by_name=True,
    )


def closure_evaluation_v3(facts: _ClosureFacts) -> ClosureEvaluationV3:
    """Speak one judgement as the v3 evaluation, committing to the edge root.

    The root is read off the candidate index's own trie, which the incremental
    maintenance updated for exactly the members that moved, so stating the
    commitment costs what reaching the judgement cost.
    """

    return ClosureEvaluationV3(
        verdict=facts.verdict,
        paths=facts.scope,
        dependency_edge_root=facts.candidate.edge_root.tagged,
        member_dependency_proofs=facts.member_dependency_proofs,
        missing_dependents=facts.missing_dependents,
        unresolved_pins=facts.unresolved_pins,
    )


def evaluate_dependency_closure(
    *,
    parent_tree: Mapping[str, bytes],
    candidate_tree: Mapping[str, bytes],
    scope: tuple[str, ...],
) -> ClosureEvaluationV3:
    """Evaluate the same closure from scratch and commit to the edge root."""

    return closure_evaluation_v3(
        _closure_facts(
            parent_tree=parent_tree,
            candidate_tree=candidate_tree,
            scope=scope,
        )
    )


__all__ = [
    "ArtifactDependencyStateV1",
    "ClosureEvaluationV3",
    "DEFERRED_PIN_TARGET_KINDS",
    "DEPENDENCY_EDGE_SET_DOMAIN",
    "DependencyIndexV1",
    "IncompleteClosureItemV1",
    "MemberDependencyProofsV1",
    "ReversePinClosureItem",
    "UnresolvedArtifactPinV1",
    "build_dependency_edge_tree",
    "build_dependency_index",
    "closure_evaluation_v3",
    "dependency_artifacts",
    "dependency_edge_members",
    "dependency_edge_root",
    "evaluate_dependency_closure",
    "judge_dependency_closure",
    "parse_dependency_artifact",
    "reverse_pin_closure",
    "update_dependency_edge_tree",
    "update_dependency_index",
    "verify_dependency_edge_root",
]
