"""Genesis-rooted replay, half-publication repair, and serving admission recovery."""

from __future__ import annotations

import json
import secrets
import shutil
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from functools import cache
from pathlib import Path
from typing import Protocol

from pydantic import ValidationError

from cruxible_client.contracts.attestations import verify_candidate_approvals
from cruxible_client.contracts.candidates import (
    CandidateRecord,
)
from cruxible_client.contracts.canonical import (
    GenerationRoot,
    SemanticRoot,
    canonical_bytes,
)
from cruxible_client.contracts.captures import ProducerReceiptResolverProtocol
from cruxible_client.contracts.claims import ClaimLawEvidence, claim_path, parse_claim_law_evidence
from cruxible_client.contracts.errors import (
    CruxibleError,
    GitError,
    InstanceIncompatiblePrereleaseContent,
    ProjectionIntegrityError,
    SettlementIntegrityError,
)
from cruxible_client.contracts.laws import ACCEPTANCE_LAWS, AcceptanceLawRegistry
from cruxible_client.contracts.principals import (
    PrincipalRegistrySnapshot,
    parse_principal_record,
    principal_registry_from_tree,
)
from cruxible_client.contracts.types import (
    CompilerCoordinate,
    GenerationDescriptor,
    GenesisCoordinate,
    GitObjectFormat,
    PrincipalRecord,
)
from cruxible_core.compiler.assembler import ProjectionAssembler
from cruxible_core.compiler.compiler import merkle_domains_for_generation
from cruxible_core.compiler.upgrades import compiler_after_record
from cruxible_core.derived.derived_runtime import BoundedCache
from cruxible_core.derived.derived_state import SnapshotTree, paths_with_prefix, row_values
from cruxible_core.derived.parse_aliases import ParseAliases
from cruxible_core.indexes.mvcc import remove_legacy_v1_pieces
from cruxible_core.indexes.projection import (
    AcceptedCoordinate,
    AcceptedProjectionCoordinate,
    AssemblerResult,
    BuildInstrumentation,
    ProjectionManifest,
    projection_manifest_name,
)
from cruxible_core.indexes.serving import (
    SERVING_MANIFEST_FILE,
    bind_current_projection,
    is_obsolete_serving_manifest,
    load_serving_manifest,
    publish_serving_manifest,
    remove_exact_projection_build,
    serving_manifest_for,
)
from cruxible_core.indexes.sqlite import (
    bind_projection,
    detect_projection_orphans,
    load_projection_manifest,
)
from cruxible_core.ledger.bootstrap import VerifiedGenesis, generation_root
from cruxible_core.ledger.checkpoints import (
    ReplayCheckpointBodyV3,
    checkpoint_body,
    discard_checkpoint,
    load_verified_checkpoint,
    write_checkpoint,
)
from cruxible_core.ledger.git import GitLedger
from cruxible_core.ledger.witness import WitnessRecord, WitnessSink
from cruxible_core.proposals.proposals import (
    ClaimQueryFactsProvider,
    EvaluatedTreeState,
    ExhaustPromotionVerifierProtocol,
    build_tree_state,
    claim_admission_accounts_from_candidate,
    claim_type_expansions_from_candidate,
    evaluate_proposal_tree,
)
from cruxible_core.proposals.settlement import (
    ChangeSetRecord,
    VerifiedGenerationBundle,
    parse_change_set_record,
    render_generation_descriptor,
    semantic_root_for_record,
)
from cruxible_core.query.backends import ClaimQueryFactsV1
from cruxible_core.startup_progress import slow_step
from cruxible_core.storage.cas import BodyProjectionProtocol
from cruxible_core.storage.preview_fence import is_previewing, refuse_write_while_previewing


@dataclass(frozen=True)
class RecoveredGeneration:
    """One acceptance- or replay-verified generation, without its artifact payload.

    A generation never carries its tree. The ledger *is* the store: every
    accepted tree is already content-addressed and deduplicated in Git, so
    retaining one copy per generation would make recovery cost O(generations x
    artifacts) of process memory for bytes Git already holds. Consumers that
    need historical artifact bytes read them back through the ledger.
    """

    sequence: int
    oid: str
    semantic_root: SemanticRoot
    descriptor: GenerationDescriptor
    generation_root: GenerationRoot
    principals: PrincipalRegistrySnapshot
    compiler: CompilerCoordinate
    # The change-set record the generation was verified against, identified by
    # its digest. Only the head keeps the parsed record resident; every other
    # generation reads it back from the ledger on demand and re-checks the
    # digest, because the ledger already holds these bytes.
    record_digest: str | None = None
    retained_record: ChangeSetRecord | None = field(default=None, compare=False, repr=False)
    record_loader: Callable[[str, str], bytes | None] | None = field(
        default=None, compare=False, repr=False
    )

    def __post_init__(self) -> None:
        if self.retained_record is not None and self.record_digest is None:
            object.__setattr__(self, "record_digest", self.retained_record.changeset_digest)

    @property
    def record(self) -> ChangeSetRecord | None:
        if self.retained_record is not None:
            return self.retained_record
        if self.record_digest is None:
            return None
        return _load_released_record(self)

    def released(self, loader: Callable[[str, str], bytes | None]) -> RecoveredGeneration:
        """The same verified generation with its parsed record left in the ledger."""
        if self.retained_record is None:
            return self
        return replace(self, retained_record=None, record_loader=loader)


# Index verified locations only. Settlement owns and weighs the sealed records
# together with their exact bytes, including those shared with history readers.
_RELEASED_RECORDS: ParseAliases[ChangeSetRecord] = ParseAliases(
    BoundedCache(max_entries=4096, max_bytes=4 * 1024 * 1024)
)


def reset_released_records() -> None:
    """Forget the verified locations (tests simulating a fresh ledger reader)."""
    _RELEASED_RECORDS.clear()


def _load_released_record(generation: RecoveredGeneration) -> ChangeSetRecord:
    assert generation.record_digest is not None
    key = (generation.oid, generation.record_digest)
    remembered = _RELEASED_RECORDS.get(key)
    if remembered is not None and remembered.sequence == generation.sequence:
        return remembered
    if generation.record_loader is None:
        raise SettlementIntegrityError("released change-set record has no ledger reader")
    path = f"changesets/cs-{generation.sequence:020d}.json"
    raw = generation.record_loader(generation.oid, path)
    if raw is None:
        raise SettlementIntegrityError(f"accepted change-set record is unavailable: {path}")
    record = parse_change_set_record(raw, path=path)
    if (
        record.sequence != generation.sequence
        or record.changeset_digest != generation.record_digest
    ):
        raise SettlementIntegrityError("ledger change-set record differs from its verified digest")
    _RELEASED_RECORDS.put(key, record)
    return record


@dataclass(frozen=True)
class _ReplayQueryFactsSource:
    """Present a replayed accepted prefix through the shared Claim-facts seam."""

    ledger: GitLedger
    history: tuple[RecoveredGeneration, ...]
    bodies: BodyProjectionProtocol

    def accepted_history(self) -> tuple[RecoveredGeneration, ...]:
        return self.history

    def tree_at(self, oid: str) -> dict[str, bytes]:
        if oid not in {generation.oid for generation in self.history}:
            raise SettlementIntegrityError(
                "query facts requested a tree outside the replayed accepted prefix"
            )
        return self.ledger.read_tree(oid)

    def body_store(self) -> BodyProjectionProtocol:
        return self.bodies


class AcceptedQueryFactsBuilder(Protocol):
    def __call__(
        self,
        source: object,
        coordinate: AcceptedProjectionCoordinate,
        *,
        predicates: tuple[str, ...] | None = None,
        subject_kinds: tuple[str, ...] | None = None,
    ) -> ClaimQueryFactsV1: ...


@dataclass(frozen=True)
class _GenerationWindow:
    """One generation plus its tree, held only for the length of one replay step.

    Replay verifies each successor against exactly its predecessor, so the walk
    needs a two-generation sliding window and nothing more. This object is the
    whole parent context a verification step receives; keeping it cohesive lets
    later incremental (merkle) verification thread additional carried-forward
    state through the same seam without re-plumbing every call site.

    `state` is the parent's derived state: its semantic member manifest, the
    merkle trie over that manifest, and its dependency index. All three are
    carried rather than recomputed, so a successor hashes only the members whose
    bytes actually changed and re-resolves only the dependency edges those
    members can move. Nothing in it is believed: every member digest it carries
    was computed in this process from bytes Git validated against their own
    content addresses, and the successor's manifest root, edge root, and law
    evidence are still checked against what the accepted receipt commits to. It
    must never be seeded from anything but a state this replay built: see
    `build_tree_state`, which is the only cold seed.
    """

    generation: RecoveredGeneration
    tree: SnapshotTree
    state: EvaluatedTreeState


def _refuse_removed_prerelease_content(
    ledger: GitLedger,
    *,
    history_oids: tuple[str, ...],
    genesis: VerifiedGenesis,
) -> None:
    """Reject authenticated retired prerelease content before any replay cache.

    The fixed-string search runs inside Git against exact content-addressed head
    blobs. Normal compatible instances never hydrate another complete tree or
    reverify a checkpointed prefix. Only a possible match pays for complete
    signature-chain authentication and exact JSON predicate confirmation.
    """

    head = history_oids[-1]
    paths = ledger.tree_paths_containing_literal(
        head,
        literal='"predicate":"knowledge.brief"',
        paths=("claim-types/knowledge/brief.json", "claims/"),
    )
    if not paths:
        return

    daemon = next(
        principal for principal in genesis.principals if principal.principal_id == "daemon"
    )
    previous_oid = history_oids[0]
    for oid in history_oids[1:]:
        if ledger.parent_of(oid) != previous_oid:
            raise SettlementIntegrityError("generation parent differs from accepted predecessor")
        if not ledger.verify_commit_with_public_key(
            oid,
            principal_id="daemon",
            public_key_hex=daemon.public_key,
        ):
            raise SettlementIntegrityError("generation daemon signature does not verify")
        principal_entry = next(
            (entry for entry in ledger.list_tree(oid) if entry.path == "principals/daemon.json"),
            None,
        )
        if principal_entry is None:
            raise SettlementIntegrityError("generation has no daemon principal registry entry")
        daemon = parse_principal_record(
            ledger.read_blob(principal_entry.oid),
            path=principal_entry.path,
        )
        if daemon.status != "active" or daemon.kind != "daemon":
            raise SettlementIntegrityError("generation daemon principal is not active")
        previous_oid = oid

    if "claim-types/knowledge/brief.json" in paths:
        raise InstanceIncompatiblePrereleaseContent(artifact_class="knowledge.brief")

    candidates = {
        entry.path: entry.oid
        for entry in ledger.list_tree(head)
        if entry.path in paths and entry.path.startswith("claims/")
    }
    blobs = ledger.read_blobs(tuple(candidates.values()))
    for oid in candidates.values():
        try:
            payload = json.loads(blobs[oid])
        except (UnicodeDecodeError, ValueError):
            continue
        if (
            isinstance(payload, dict)
            and isinstance(payload.get("statement"), dict)
            and payload["statement"].get("predicate") == "knowledge.brief"
        ):
            raise InstanceIncompatiblePrereleaseContent(artifact_class="knowledge.brief")


def _materialize_successor_tree(
    ledger: GitLedger,
    *,
    parent_oid: str,
    oid: str,
    parent_tree: Mapping[str, bytes],
) -> SnapshotTree:
    """Build a successor's exact tree as its parent plus only the changed members.

    `ledger.read_tree(oid)` reads every member of every generation, which makes
    replay cost O(generations x members) of blob reads for bytes that mostly did
    not change. Git already knows which members changed, and knows it exactly:
    an entry Git omits from the diff has the same mode and the same
    content-addressed object ID in both trees, so its bytes are identical by
    construction rather than by assumption. Only the changed members are read.

    The result is byte-identical to `read_tree(oid)`, including iteration order:
    a recursive Git listing is ordered as if every directory entry carried a
    trailing separator, which for full paths is exactly byte order, so the
    ordered snapshot provides that order without sorting the parent again.

    The tamper posture is unchanged. Every carried member's bytes were read from
    Git in this same process (at the window's cold seed or at an earlier step of
    this walk), Git validates each object against its own content address on
    read, and the successor's manifest still verifies against the manifest root
    the accepted change-set record commits to.
    """

    changes = ledger.changed_entries(parent_oid, oid)
    blobs = ledger.read_blobs([change.oid for change in changes if change.oid is not None])
    root = parent_tree if isinstance(parent_tree, SnapshotTree) else SnapshotTree(parent_tree)
    materialized = root.fork()
    for change in changes:
        if change.oid is None:
            if change.path not in materialized:
                raise SettlementIntegrityError(
                    f"generation deletes a member absent from its predecessor: {change.path}"
                )
            del materialized[change.path]
            continue
        if change.mode != "100644":
            # `read_tree` refuses the same non-regular-file members before any
            # blob is read; a successor may not smuggle one past replay.
            raise GitError(f"ledger tree contains unsupported {change.mode} member: {change.path}")
        if (change.status == "A") != (change.path not in materialized):
            raise SettlementIntegrityError(
                f"generation change status differs from its predecessor tree: {change.path}"
            )
        try:
            materialized[change.path] = blobs[change.oid]
        except (CruxibleError, ValueError) as exc:
            raise GitError(f"invalid ledger member path: {change.path}") from exc
    return materialized.snapshot()


@dataclass(frozen=True)
class RecoveredInstanceState:
    genesis: VerifiedGenesis
    head: RecoveredGeneration
    history: tuple[RecoveredGeneration, ...]
    coordinate: AcceptedProjectionCoordinate
    projection: AssemblerResult | None


def _parse_note(content: bytes, *, oid: str) -> GenerationDescriptor:
    try:
        descriptor = GenerationDescriptor.model_validate_json(content)
    except (ValueError, ValidationError) as exc:
        raise SettlementIntegrityError(f"generation descriptor note is invalid: {oid}") from exc
    if canonical_bytes(descriptor.model_dump(mode="json")) + b"\n" != content:
        raise SettlementIntegrityError(f"generation descriptor note is not canonical: {oid}")
    return descriptor


def candidate_from_change_set_record(record: ChangeSetRecord) -> CandidateRecord:
    """Recover the validated candidate one accepted receipt settled."""

    return CandidateRecord(
        tag=(
            "playbill-validated-candidate-v3"
            if record.tag == "playbill-changeset-v3"
            else "playbill-validated-candidate-v4"
        ),
        candidate=record.candidate,
        candidate_digest=record.candidate_digest,
        required_tier=record.required_tier,
        approval_requirements=record.approval_requirements,
        activation_policy=record.activation_policy,
        closure_proof=record.closure_proof,
        members=record.members,
        law_evidence=record.law_evidence,
        law_digests=record.law_digests,
        compiler_digest=record.compiler_digest,
    )


def prepared_generation_for_handoff(
    ledger: GitLedger,
    *,
    parent: RecoveredGeneration,
    bundle: VerifiedGenerationBundle,
    candidate: CandidateRecord,
) -> RecoveredGeneration | None:
    """Detach a just-prepared successor, preserving replay-only checks.

    This is an internal handoff for an owned prepare/publish operation, not a
    verifier for arbitrary bundles. Settlement has already re-evaluated the
    candidate, checked approvals and roots, and compared stored tree bytes.
    Suspected retired content keeps the full authenticated recovery path.
    """
    if bundle.settlement.base_oid != parent.oid or ledger.parent_of(bundle.oid) != parent.oid:
        raise SettlementIntegrityError("generation parent differs from accepted predecessor")
    daemon = parent.principals.require_active("daemon")
    if not ledger.verify_commit_with_public_key(
        bundle.oid, principal_id="daemon", public_key_hex=daemon.public_key
    ):
        raise SettlementIntegrityError("generation daemon signature does not verify")
    changes = [
        change
        for change in ledger.changed_entries(parent.oid, bundle.oid)
        if change.path.startswith("changesets/")
    ]
    if len(changes) != 1 or changes[0].status != "A" or changes[0].path != bundle.record_path:
        raise SettlementIntegrityError("generation must append exactly one change-set record")
    record = parse_change_set_record(bundle.tree[bundle.record_path], path=bundle.record_path)
    if record.sequence != parent.sequence + 1:
        raise SettlementIntegrityError("change-set sequence is not contiguous")
    if bundle.record_path != f"changesets/cs-{record.sequence:020d}.json":
        raise SettlementIntegrityError("change-set path differs from its sequence")
    if candidate_from_change_set_record(record) != candidate:
        raise SettlementIntegrityError("stored change-set candidate differs from preparation")
    # A knowledge.brief Claim pins its ClaimType, so the type's presence decides
    # this for every Claim carried unchanged from the accepted base (a blob
    # reference); only Claims held as bytes -- the ones this change wrote, or
    # every Claim of a plain mapping -- are read.
    rows = row_values(bundle.tree)
    claim_paths = [
        path
        for path in bundle.tree
        if path.startswith("claims/") and (rows is None or isinstance(rows[path], bytes))
    ]
    if "claim-types/knowledge/brief.json" in bundle.tree or any(
        b'"predicate":"knowledge.brief"' in bundle.tree[path] for path in claim_paths
    ):
        return None
    return RecoveredGeneration(
        sequence=record.sequence,
        oid=bundle.oid,
        semantic_root=bundle.semantic_root,
        descriptor=bundle.descriptor.model_copy(deep=True),
        generation_root=bundle.generation_root,
        principals=principal_registry_from_tree(
            bundle.tree, semantic_root=bundle.semantic_root.tagged
        ),
        retained_record=record,
        compiler=compiler_after_record(record),
    )


class _LedgerArtifactVersions:
    """Historical artifact versions read straight from the signed ledger.

    Outside the verified replay prefix (for example, at an erasure's own
    later head), walk back from the specified generation, reading only the paths of
    one family that each generation changed. A walk stops as soon as it finds
    the version and resumes from where it stopped for the next lookup, so each
    prefix is read at most once however many members ask, in any order.
    """

    def __init__(self, ledger: GitLedger) -> None:
        self._ledger = ledger
        # (start oid, family) -> (versions found, next generation to read or None)
        self._walks: dict[tuple[str, str], tuple[dict[str, tuple[str, bytes]], str | None]] = {}

    def __call__(
        self, coordinate: AcceptedCoordinate, artifact_digest: str, *, family: str
    ) -> tuple[str, bytes] | None:
        from cruxible_core.claims.closure import parse_dependency_artifact

        key = (coordinate.git_oid, family)
        versions, oid = self._walks.get(key, ({}, coordinate.git_oid))
        while artifact_digest not in versions and oid is not None:
            parent = self._ledger.parent_of(oid)
            paths = (
                tuple(self._ledger.read_tree(oid))
                if parent is None
                else self._ledger.changed_tree_paths(parent, oid)
            )
            wanted = tuple(
                path for path in paths if path.startswith(family) and path.endswith(".json")
            )
            for path, content in self._ledger.blobs_at(oid, wanted).items():
                state = parse_dependency_artifact(path, content)
                if state is not None:
                    versions.setdefault(state.artifact_digest, (path, content))
            oid = parent
        self._walks[key] = (versions, oid)
        return versions.get(artifact_digest)


@dataclass(frozen=True)
class _RetainedTree(Mapping[str, bytes]):
    """A historical law usually asks for just one Claim and its exact owners."""

    ledger: GitLedger
    oid: str

    def __getitem__(self, path: str) -> bytes:
        content = self.ledger.blob_at(self.oid, path)
        if content is None:
            raise KeyError(path)
        return content

    def __iter__(self) -> Iterator[str]:
        return iter(self.ledger.paths_at(self.oid))

    def __len__(self) -> int:
        return len(self.ledger.paths_at(self.oid))


class _ReplayHistory:
    """Locations in the verified prefix, without retaining trees or parsed receipts.

    Only completed generations enter this index. A digest covers the identity
    and predecessor, so its first accepted occurrence proves membership at
    every later coordinate. Exact bytes still come from the authenticated Git
    object and Claim law evidence from its digest-checked receipt.
    """

    _FAMILIES = (
        "subjects/",
        "capture-contracts/",
        "procedures/",
        "providers/",
        "lines/",
        "claims/",
    )

    def __init__(self, ledger: GitLedger, history: list[RecoveredGeneration]) -> None:
        self.ledger = ledger
        self.history = history
        self.coordinates = {_referent(g): g.sequence for g in history}
        self._locations: dict[str, tuple[int, str, int]] = {}
        self._unindexed = len(history) - 1
        self._other = _LedgerArtifactVersions(ledger)

    def _index(self, generation: RecoveredGeneration) -> None:
        record = generation.record
        assert record is not None
        for offset, member in enumerate(record.members):
            digest = member.candidate_artifact_digest
            if digest is None or not member.path.startswith(self._FAMILIES):
                continue
            previous = self._locations.get(digest)
            if previous is None or generation.sequence < previous[0]:
                self._locations[digest] = (generation.sequence, member.path, offset)

    def remember(self, generation: RecoveredGeneration) -> None:
        self._index(generation)
        self.coordinates[_referent(generation)] = generation.sequence

    def _location(self, at: AcceptedCoordinate, digest: str) -> tuple[int, str, int] | None:
        limit = self.coordinates[at]
        location = self._locations.get(digest)
        # Only a checkpoint can leave an unindexed prefix. Read its released
        # receipts on first demand, at most once across all historical lookups.
        while self._unindexed and (location is None or location[0] > limit):
            self._index(self.history[self._unindexed])
            self._unindexed -= 1
            location = self._locations.get(digest)
        return location if location is not None and location[0] <= limit else None

    def artifact(
        self, coordinate: AcceptedCoordinate, artifact_digest: str, *, family: str
    ) -> tuple[str, bytes] | None:
        if coordinate not in self.coordinates or family not in self._FAMILIES:
            return self._other(coordinate, artifact_digest, family=family)
        location = self._location(coordinate, artifact_digest)
        if location is None:
            # Genesis has no change-set receipt. Its one immutable inventory
            # is shared by all misses, regardless of the requested cutoff.
            return self._other(_referent(self.history[0]), artifact_digest, family=family)
        sequence, path, _ = location
        if not path.startswith(family):
            return None
        return path, _RetainedTree(self.ledger, self.history[sequence].oid)[path]

    def claim_law(
        self, at: AcceptedCoordinate, identity: str, artifact_digest: str
    ) -> ClaimLawEvidence | None:
        location = self._location(at, artifact_digest)
        if location is None:
            return None
        sequence, path, offset = location
        if path != claim_path(identity.removeprefix("Claim:")):
            return None
        record = self.history[sequence].record
        assert record is not None
        # Receipt validation requires exactly one law per member in the same order.
        raw = record.law_evidence[offset].result.get("claim_evidence")
        return None if raw is None else parse_claim_law_evidence(raw)

    def principal(self, at: AcceptedCoordinate, name: str) -> PrincipalRecord:
        return self.history[self.coordinates[at]].principals.require_active(name)

    def tree(self, oid: str) -> Mapping[str, bytes]:
        return _RetainedTree(self.ledger, oid)


def _verify_successor(
    ledger: GitLedger,
    oid: str,
    *,
    window: _GenerationWindow,
    repository_path: str,
    object_format: GitObjectFormat,
    instance_id: str,
    bodies: BodyProjectionProtocol,
    laws: AcceptanceLawRegistry,
    promotion_verifier: ExhaustPromotionVerifierProtocol | None,
    producer_receipt_resolver: ProducerReceiptResolverProtocol | None,
    query_facts_provider: ClaimQueryFactsProvider | None,
    lookups: _ReplayHistory | None = None,
) -> _GenerationWindow:
    """Verify one successor against its parent window and return the next window."""

    parent = window.generation
    compiler = parent.compiler
    parent_tree = window.tree
    if ledger.parent_of(oid) != parent.oid:
        raise SettlementIntegrityError("generation parent differs from accepted predecessor")
    daemon = parent.principals.require_active("daemon")
    if not ledger.verify_commit_with_public_key(
        oid,
        principal_id="daemon",
        public_key_hex=daemon.public_key,
    ):
        raise SettlementIntegrityError("generation daemon signature does not verify")
    tree = _materialize_successor_tree(
        ledger,
        parent_oid=parent.oid,
        oid=oid,
        parent_tree=parent_tree,
    )
    # The sealed Git delta includes every physical change, even to a
    # non-semantic path. No predecessor receipt may be replaced or deleted.
    edits = tree.edits_from(parent_tree)
    assert edits is not None
    added = [path for path in edits if path.startswith("changesets/")]
    if any(path in parent_tree for path in added):
        raise SettlementIntegrityError("generation modified a predecessor change-set record")
    if len(added) != 1:
        raise SettlementIntegrityError("generation must add exactly one change-set record")
    record_path = added[0]
    record = parse_change_set_record(tree[record_path], path=record_path)
    if record.sequence != parent.sequence + 1:
        raise SettlementIntegrityError("change-set sequence is not contiguous")
    expected_path = f"changesets/cs-{record.sequence:020d}.json"
    if record_path != expected_path:
        raise SettlementIntegrityError("change-set path differs from its sequence")

    candidate = candidate_from_change_set_record(record)
    parent_coordinate = AcceptedProjectionCoordinate(
        instance_id=instance_id,
        repository_path=repository_path,
        git_object_format=object_format,
        git_oid=parent.oid,
        semantic_root=parent.semantic_root.tagged,
        generation_root=parent.generation_root.tagged,
        compiler=compiler,
    )
    # The parent's carried state enters here and the successor's comes back out,
    # so one traversal of the change set serves the law re-evaluation, the
    # manifest commitment, the semantic diff, and the dependency edge root.
    reevaluated = evaluate_proposal_tree(
        base_tree=parent_tree,
        current_tree=parent_tree,
        proposed_tree=tree,
        current=parent_coordinate,
        bodies=bodies,
        timestamp=record.candidate.timestamp,
        rebased=False,
        actor_id=record.actor_binding.actor_id,
        claim_type_expansions=claim_type_expansions_from_candidate(candidate),
        query_facts_provider=query_facts_provider,
        replay_claim_admission_accounts=claim_admission_accounts_from_candidate(candidate),
        retained_tree=ledger.read_tree if lookups is None else lookups.tree,
        historical_artifact_provider=(
            _LedgerArtifactVersions(ledger) if lookups is None else cache(lookups.artifact)
        ),
        claim_law_provider=None if lookups is None else lookups.claim_law,
        attestation_principal_provider=None if lookups is None else lookups.principal,
        promotion_verifier=promotion_verifier,
        producer_receipt_resolver=producer_receipt_resolver,
        parent_state=window.state,
        principal_registry_provider=lambda _: parent.principals,
        accepted_referents_provider=None if lookups is None else lambda _: lookups.coordinates,
        acceptance_laws=laws,
        # A settled generation replays its delegated authority from the parent state.
        delegated_mandate_digest=record.mandate_digest,
        historical_law_coordinates={
            member.path: (
                member.law_identifier,
                candidate.law_digests[member.law_identifier],
            )
            for member in candidate.members
        },
        replaying_accepted=True,
        candidate_record_tag=candidate.tag,
    )
    reproduced = reevaluated.candidate
    if reproduced is None or reevaluated.diagnostics or reevaluated.state is None:
        raise SettlementIntegrityError("generation candidate law/closure evidence diverged")
    if reevaluated.tree != tree:
        raise SettlementIntegrityError("generation derivative cards do not reproduce exactly")
    state = reevaluated.state
    # Named before the whole-object comparison so a tampered manifest or scope is
    # reported as what it is. Both values were recomputed from this generation's
    # own member bytes; the comparison is against what its receipt commits to.
    if reproduced.candidate.candidate_manifest_root != record.candidate.candidate_manifest_root:
        raise SettlementIntegrityError("generation manifest root differs from C_s")
    if (
        reproduced.candidate.semantic_diff_digest != record.candidate.semantic_diff_digest
        or reproduced.candidate.scope != record.candidate.scope
    ):
        raise SettlementIntegrityError("generation semantic diff differs from C_s")
    if reproduced != candidate:
        raise SettlementIntegrityError("generation candidate law/closure evidence diverged")
    for identifier, digest in record.law_digests.items():
        laws.require_historical(identifier=identifier, digest=digest)
    principal_lifecycle = all(
        member.artifact_kind == "principal-lifecycle" for member in candidate.members
    )
    verified_approvals = verify_candidate_approvals(
        candidate,
        record.approvals,
        principals=parent.principals,
        creator_principal_id=record.actor_binding.actor_id,
        purpose="principal-lifecycle" if principal_lifecycle else "ordinary-artifact",
    )
    if (
        any(member.artifact_kind == "compiler-upgrade" for member in candidate.members)
        and not verified_approvals
    ):
        raise SettlementIntegrityError("compiler upgrade requires a signed client approval")

    if principal_lifecycle and record.actor_binding.actor_id not in {
        approval.signer_id for approval in verified_approvals
    }:
        raise SettlementIntegrityError(
            "principal lifecycle actor did not cryptographically approve the transition"
        )
    approval_digests = tuple(sorted(item.digest.tagged for item in verified_approvals))
    semantic_root = semantic_root_for_record(
        record,
        approval_digests=approval_digests,
        parent_semantic_root=parent.semantic_root.tagged,
    )
    descriptor = GenerationDescriptor(
        semantic_root=semantic_root.value,
        git_oid=oid,
        parent_generation_root=parent.generation_root.value,
    )
    computed_generation_root = generation_root(descriptor)
    note = ledger.read_generation_note(oid)
    if note is not None and _parse_note(note, oid=oid) != descriptor:
        raise SettlementIntegrityError("generation descriptor note differs from replay")
    if any(path.startswith("principals/") for path in edits):
        principals = principal_registry_from_tree(
            {path: tree[path] for path in paths_with_prefix(tree, "principals/")},
            semantic_root=semantic_root.tagged,
        )
    else:
        principals = parent.principals.model_copy(update={"semantic_root": semantic_root.tagged})
    return _GenerationWindow(
        generation=RecoveredGeneration(
            sequence=record.sequence,
            oid=oid,
            semantic_root=semantic_root,
            descriptor=descriptor,
            generation_root=computed_generation_root,
            principals=principals,
            retained_record=record,
            compiler=compiler_after_record(record),
        ),
        tree=tree.as_root(),
        state=state,
    )


def _referent(generation: RecoveredGeneration) -> AcceptedCoordinate:
    return AcceptedCoordinate(
        git_oid=generation.oid,
        semantic_root=generation.semantic_root.tagged,
        generation_root=generation.generation_root.tagged,
        compiler_digest=generation.compiler.rule_digest,
    )


def _projection_for_head(
    ledger: GitLedger,
    *,
    coordinate: AcceptedProjectionCoordinate,
    history: tuple[RecoveredGeneration, ...],
    publication_directory: Path,
    bodies: BodyProjectionProtocol,
) -> AssemblerResult:
    assembler = ProjectionAssembler(
        ledger,
        accepted=coordinate,
        publication_directory=publication_directory,
        bodies=bodies,
        accepted_coordinates_by_sequence={
            generation.sequence: _referent(generation) for generation in history
        },
    )
    request = assembler.request(
        output_staging_directory=publication_directory / f".stage-{secrets.token_hex(12)}"
    )
    manifest_path = publication_directory / projection_manifest_name(request)
    if manifest_path.exists():
        try:
            manifest = load_projection_manifest(manifest_path)
            with bind_projection(manifest_path, expected=coordinate):
                pass
            return _result_for_manifest(manifest_path, manifest)
        except ProjectionIntegrityError:
            # The projection is disposable, so a corrupt/torn copy is rebuilt
            # straight into projection.sqlite3.
            refuse_write_while_previewing("instance recovery")
            manifest_path.unlink(missing_ok=True)
    refuse_write_while_previewing("instance recovery")
    # Rebuilding a fresh projection.sqlite3 replaces any older MVCC generations;
    # clear stale projection manifests and any pre-0.7 legacy piece-*.sqlite files.
    for entry in publication_directory.iterdir():
        if (
            entry.name.startswith("projection-")
            and entry.name.endswith(".json")
            and entry.is_file()
            and not entry.is_symlink()
        ):
            entry.unlink(missing_ok=True)
    remove_legacy_v1_pieces(publication_directory)
    with slow_step(
        "projection_rebuild", instance_id=coordinate.instance_id, git_oid=coordinate.git_oid
    ) as step:
        result = assembler.assemble(request)
        step.set(rows=sum(result.row_counts.values()))
    return result


def _result_for_manifest(path: Path, manifest: ProjectionManifest) -> AssemblerResult:
    return AssemblerResult(
        manifest_path=str(path),
        manifest=manifest,
        git_oid=manifest.git_oid,
        semantic_root=manifest.semantic_root,
        generation_root=manifest.generation_root,
        logical_digest=manifest.logical_digest,
        row_counts=manifest.row_counts,
        instrumentation=BuildInstrumentation(
            phase_nanoseconds={},
            high_water_memory_bytes=None,
        ),
    )


def _clean_unaccepted_publications(
    ledger: GitLedger,
    *,
    history: tuple[RecoveredGeneration, ...],
    instance_id: str,
    object_format: GitObjectFormat,
    publication_directory: Path,
) -> None:
    """Retire only projection builds proven outside accepted main history."""

    accepted_oids = {generation.oid for generation in history}
    manifests = sorted(
        publication_directory.glob("projection-*.json"),
        key=lambda path: path.name.encode("utf-8"),
    )
    for path in manifests:
        try:
            manifest = load_projection_manifest(path)
        except ProjectionIntegrityError:
            # A malformed immutable build is never authority and cannot serve.
            refuse_write_while_previewing("instance recovery")
            path.unlink(missing_ok=True)
            continue
        if manifest.git_oid in accepted_oids:
            continue
        expected = AcceptedProjectionCoordinate(
            instance_id=instance_id,
            repository_path=str(ledger.path.resolve(strict=True)),
            git_object_format=object_format,
            git_oid=manifest.git_oid,
            semantic_root=manifest.semantic_root,
            generation_root=manifest.generation_root,
            compiler=CompilerCoordinate(rule_digest=manifest.compiler_digest),
        )
        with bind_projection(path, expected=expected):
            pass
        refuse_write_while_previewing("instance recovery")
        remove_exact_projection_build(
            _result_for_manifest(path, manifest),
            expected=manifest,
        )
        if ledger.object_exists(manifest.git_oid):
            ledger.collect_unreachable_generation(manifest.git_oid)


def _clean_unaccepted_generations(
    ledger: GitLedger,
    *,
    history: tuple[RecoveredGeneration, ...],
    repository_path: str,
    object_format: GitObjectFormat,
    instance_id: str,
    bodies: BodyProjectionProtocol,
    laws: AcceptanceLawRegistry,
    promotion_verifier: ExhaustPromotionVerifierProtocol | None,
    producer_receipt_resolver: ProducerReceiptResolverProtocol | None,
    query_facts_builder: AcceptedQueryFactsBuilder | None,
) -> None:
    """Collect exact replay-valid generation commits that never settled on main."""

    by_oid = {generation.oid: generation for generation in history}
    for oid in ledger.unreachable_commits():
        try:
            parent_oid = ledger.parent_of(oid)
            parent = by_oid.get(parent_oid or "")
            if parent is None:
                continue
            # Most unreachable commits are unsigned proposal/review residue,
            # not failed generations. Reject that necessary condition before
            # reading and deriving an entire accepted parent tree for each one.
            # A passing signature is only a prefilter: the full successor proof
            # below still decides whether targeted collection is permitted.
            daemon = parent.principals.require_active("daemon")
            if not ledger.verify_commit_with_public_key(
                oid,
                principal_id="daemon",
                public_key_hex=daemon.public_key,
            ):
                continue
            # The parent tree is read back from the ledger for exactly this
            # check and released with the window when the iteration ends. Its
            # manifest is computed cold: this window is built from an arbitrary
            # accepted parent, so no replay-carried manifest applies to it.
            parent_tree = SnapshotTree(ledger.read_tree(parent.oid))
            query_source = _ReplayQueryFactsSource(
                ledger=ledger,
                history=history,
                bodies=bodies,
            )
            _verify_successor(
                ledger,
                oid,
                window=_GenerationWindow(
                    generation=parent,
                    tree=parent_tree,
                    state=build_tree_state(
                        parent_tree,
                        by_name=True,
                        domains=merkle_domains_for_generation(
                            parent.compiler, sequence=parent.sequence
                        ),
                    ),
                ),
                repository_path=repository_path,
                object_format=object_format,
                instance_id=instance_id,
                bodies=bodies,
                laws=laws,
                promotion_verifier=promotion_verifier,
                producer_receipt_resolver=producer_receipt_resolver,
                query_facts_provider=(
                    None
                    if query_facts_builder is None
                    else lambda coordinate, *, predicates=None, subject_kinds=None: (
                        query_facts_builder(
                            query_source,
                            coordinate,
                            predicates=predicates,
                            subject_kinds=subject_kinds,
                        )
                    )
                ),
            )
            ledger.collect_unreachable_generation(oid)
        except CruxibleError:
            # Unaccepted Git garbage cannot affect service admission. Only a
            # complete replay-valid generation is eligible for targeted deletion.
            continue


def _clean_torn_projection_files(publication_directory: Path) -> None:
    """Remove detector-proven staging/unreferenced output after replay."""

    for orphan in detect_projection_orphans(publication_directory):
        refuse_write_while_previewing("instance recovery")
        path = Path(orphan.path)
        if orphan.kind == "staging-build":
            if path.is_symlink() or not path.is_dir() or path.parent != publication_directory:
                raise ProjectionIntegrityError("projection staging cleanup target is unsafe")
            shutil.rmtree(path)
        elif orphan.kind in {"unreferenced-piece", "malformed-manifest"}:
            if path.is_symlink() or not path.is_file() or path.parent != publication_directory:
                raise ProjectionIntegrityError("projection orphan cleanup target is unsafe")
            path.unlink()
        elif orphan.kind == "missing-piece":
            manifest_name = orphan.detail.removeprefix("referenced by ")
            manifest_path = publication_directory / manifest_name
            if (
                manifest_name == orphan.detail
                or Path(manifest_name).name != manifest_name
                or not manifest_name.startswith("projection-")
                or not manifest_name.endswith(".json")
                or manifest_path.is_symlink()
                or not manifest_path.is_file()
                or manifest_path.parent != publication_directory
            ):
                raise ProjectionIntegrityError("accepted projection manifest names a missing piece")
            manifest_path.unlink()
    for path in publication_directory.glob(".serving-*.tmp"):
        if path.is_symlink() or not path.is_file() or path.parent != publication_directory:
            raise ProjectionIntegrityError("serving temporary cleanup target is unsafe")
        refuse_write_while_previewing("instance recovery")
        path.unlink()
    if any(
        entry.name.startswith("piece-") and entry.name.endswith(".sqlite") and entry.is_file()
        for entry in publication_directory.iterdir()
    ):
        refuse_write_while_previewing("instance recovery")
        remove_legacy_v1_pieces(publication_directory)


def _repair_serving(
    publication_directory: Path,
    *,
    coordinate: AcceptedProjectionCoordinate,
    projection: AssemblerResult,
) -> None:
    serving_path = publication_directory / SERVING_MANIFEST_FILE
    if serving_path.is_symlink():
        raise ProjectionIntegrityError("canonical serving manifest is malformed")
    if serving_path.exists():
        try:
            serving = load_serving_manifest(publication_directory)
        except ProjectionIntegrityError:
            if not is_obsolete_serving_manifest(
                publication_directory,
                instance_id=coordinate.instance_id,
                git_object_format=coordinate.git_object_format,
            ):
                raise
        else:
            if (
                serving.instance_id != coordinate.instance_id
                or serving.git_object_format != coordinate.git_object_format
            ):
                raise ProjectionIntegrityError("serving manifest differs from accepted coordinate")
            # A storage-schema or logical-digest rebuild can publish a different
            # manifest for the same accepted coordinate, even under the same name.
            # Only a pointer to exactly this verified manifest is kept; any other
            # is republished rather than reopening the retired projection.
            if serving == serving_manifest_for(projection):
                with bind_current_projection(publication_directory, expected=coordinate):
                    return
    publish_serving_manifest(publication_directory, projection)
    with bind_current_projection(publication_directory, expected=coordinate):
        pass


def _repair_witness(
    history: tuple[RecoveredGeneration, ...],
    *,
    instance_id: str,
    object_format: GitObjectFormat,
    witness: WitnessSink,
) -> None:
    expected = tuple(
        WitnessRecord(
            instance_id=instance_id,
            object_format=object_format,
            head_oid=generation.oid,
            semantic_root=generation.semantic_root.tagged,
            generation_root=generation.generation_root.tagged,
            sequence=generation.sequence,
        )
        for generation in history
        if generation.sequence > 0
    )
    latest = witness.latest(instance_id)
    start = 0
    if latest is not None:
        matches = [
            index for index, record in enumerate(expected) if record.sequence == latest.sequence
        ]
        if len(matches) != 1 or expected[matches[0]] != latest:
            raise SettlementIntegrityError("external witness state differs from replayed history")
        start = matches[0] + 1
    for record in expected[start:]:
        witness.publish(record)


def _collect_unaccepted(
    ledger: GitLedger,
    *,
    history: tuple[RecoveredGeneration, ...],
    repository_path: str,
    object_format: GitObjectFormat,
    instance_id: str,
    bodies: BodyProjectionProtocol,
    laws: AcceptanceLawRegistry,
    promotion_verifier: ExhaustPromotionVerifierProtocol | None,
    producer_receipt_resolver: ProducerReceiptResolverProtocol | None,
    query_facts_builder: AcceptedQueryFactsBuilder | None,
) -> None:
    """Collect generations left in flight, holding writers off for the scan."""

    with ledger.unaccepted_cleanup() as markers:
        if markers is not None:
            _clean_unaccepted_generations(
                ledger,
                history=history,
                repository_path=repository_path,
                object_format=object_format,
                instance_id=instance_id,
                bodies=bodies,
                laws=laws,
                promotion_verifier=promotion_verifier,
                producer_receipt_resolver=producer_receipt_resolver,
                query_facts_builder=query_facts_builder,
            )
            ledger.complete_unaccepted_cleanup(markers)


def recover_instance(
    ledger: GitLedger,
    *,
    genesis: VerifiedGenesis,
    instance_id: str,
    object_format: GitObjectFormat,
    compiler: CompilerCoordinate,
    publication_directory: Path | None,
    bodies: BodyProjectionProtocol,
    witness: WitnessSink | None = None,
    laws: AcceptanceLawRegistry = ACCEPTANCE_LAWS,
    promotion_verifier: ExhaustPromotionVerifierProtocol | None = None,
    producer_receipt_resolver: ProducerReceiptResolverProtocol | None = None,
    query_facts_builder: AcceptedQueryFactsBuilder | None = None,
    checkpoint_directory: Path | None = None,
) -> RecoveredInstanceState:
    """Replay accepted history and repair only deterministic post-CAS publication.

    When `checkpoint_directory` names a verifiable local checkpoint, the prefix
    it summarizes is re-derived from the ledger instead of re-verified, and only
    the suffix after it is replayed. An unusable checkpoint is discarded and the
    replay is genesis-rooted, so the answer never depends on the cache.

    Pass ``publication_directory=None`` for offline verification. This always
    verifies the entire signed prefix from genesis, including any query facts
    requested by its laws, without performing serving repairs or publication.
    """
    if publication_directory is None and (checkpoint_directory is not None or witness is not None):
        raise ValueError("offline verification cannot use a checkpoint or repair a witness")

    history_oids = ledger.main_history()
    if not history_oids or history_oids[0] != genesis.oid:
        raise SettlementIntegrityError("main history is not rooted at verified genesis")
    _refuse_removed_prerelease_content(ledger, history_oids=history_oids, genesis=genesis)
    genesis_coordinate = GenesisCoordinate(
        git_oid=genesis.oid,
        bootstrap_root=genesis.bootstrap_root.tagged,
        semantic_root=genesis.semantic_root.tagged,
        generation_root=genesis.generation_root.tagged,
    )
    genesis_principals = principal_registry_from_tree(
        genesis.tree,
        semantic_root=genesis.semantic_root.tagged,
    )
    genesis_generation = RecoveredGeneration(
        sequence=0,
        oid=genesis.oid,
        semantic_root=genesis.semantic_root,
        descriptor=genesis.descriptor,
        generation_root=genesis.generation_root,
        principals=genesis_principals,
        compiler=compiler,
    )
    repository_path = str(ledger.path.resolve(strict=True))
    seed = load_verified_checkpoint(
        ledger,
        checkpoint_directory,
        genesis=genesis,
        instance_id=instance_id,
        object_format=object_format,
        compiler=compiler,
        genesis_coordinate=genesis_coordinate,
    )
    if seed is None:
        history: list[RecoveredGeneration] = [genesis_generation]
        # A two-generation sliding window: rebinding `window` releases the
        # predecessor's tree, so replay memory stays flat in the history length.
        # Genesis is the one cold manifest of the walk; every later generation
        # carries its predecessor's digests forward for byte-identical members.
        # Generation 0 (genesis) is pinned to Merkle v1 across compiler
        # revisions; gen 1+ under compiler revision 78 transitions once to v2.
        window = _GenerationWindow(
            generation=genesis_generation,
            tree=SnapshotTree(genesis.tree),
            state=build_tree_state(
                genesis.tree,
                by_name=True,
                domains=merkle_domains_for_generation(genesis_generation.compiler, sequence=0),
            ),
        )
    else:
        last = len(seed.prefix) - 1
        history = [
            RecoveredGeneration(
                sequence=generation.sequence,
                oid=generation.oid,
                semantic_root=generation.semantic_root,
                descriptor=generation.descriptor,
                generation_root=generation.generation_root,
                principals=generation.principals,
                compiler=generation.compiler,
                record_digest=(
                    generation.record_digest
                    if generation.record_digest is not None
                    else (None if generation.record is None else generation.record.changeset_digest)
                ),
                retained_record=generation.record if index == last else None,
                record_loader=(
                    ledger.record_at
                    if index < last
                    and (generation.record_digest is not None or generation.record is not None)
                    else None
                ),
            )
            for index, generation in enumerate(seed.prefix)
        ]
        window = None
        if len(history_oids) > len(history):
            # Only a suffix to replay needs the checkpoint coordinate's tree.
            try:
                window = _GenerationWindow(
                    generation=history[-1],
                    tree=SnapshotTree(seed.tree),
                    state=seed.state,
                )
            except CruxibleError:
                # A checkpoint whose tree no longer reproduces is discarded and
                # the reopen replays from genesis, as for any unusable one.
                assert checkpoint_directory is not None
                discard_checkpoint(checkpoint_directory)
                return recover_instance(
                    ledger,
                    genesis=genesis,
                    instance_id=instance_id,
                    object_format=object_format,
                    compiler=compiler,
                    publication_directory=publication_directory,
                    bodies=bodies,
                    witness=witness,
                    laws=laws,
                    promotion_verifier=promotion_verifier,
                    producer_receipt_resolver=producer_receipt_resolver,
                    query_facts_builder=query_facts_builder,
                    checkpoint_directory=checkpoint_directory,
                )
    replayed_from = len(history)
    lookups = _ReplayHistory(ledger, history) if window is not None else None
    for oid in history_oids[replayed_from:]:
        assert window is not None and lookups is not None
        window = _verify_successor(
            ledger,
            oid,
            window=window,
            repository_path=repository_path,
            object_format=object_format,
            instance_id=instance_id,
            bodies=bodies,
            laws=laws,
            promotion_verifier=promotion_verifier,
            producer_receipt_resolver=producer_receipt_resolver,
            lookups=lookups,
            query_facts_provider=(
                None
                if query_facts_builder is None
                else lambda coordinate, *, predicates=None, subject_kinds=None: query_facts_builder(
                    # Freeze the exact verified prefix only when a law requests facts.
                    _ReplayQueryFactsSource(ledger, tuple(history), bodies),
                    coordinate,
                    predicates=predicates,
                    subject_kinds=subject_kinds,
                )
            ),
        )
        if history:
            history[-1] = history[-1].released(ledger.record_at)
        history.append(window.generation)
        lookups.remember(window.generation)
    del lookups
    head = history[-1]
    compiler = head.compiler
    checkpoint: ReplayCheckpointBodyV3 | None = None
    # A checkpoint already at the head is left as it is; only a replayed
    # suffix (or a genesis walk) produces a new one.
    if checkpoint_directory is not None and head.sequence > 0 and window is not None:
        checkpoint = checkpoint_body(
            instance_id=instance_id,
            object_format=object_format,
            compiler=compiler,
            genesis=genesis_coordinate,
            sequence=head.sequence,
            git_oid=head.oid,
            semantic_root=head.semantic_root.tagged,
            generation_root=head.generation_root.tagged,
            parent_generation_root=history[-2].generation_root.tagged,
            tree=window.tree,
            members=window.state.members,
            merkle=window.state.merkle,
        )
    # Release the head tree before projection assembly, the peak-memory phase.
    del window
    recovered_history = tuple(history)
    coordinate = AcceptedProjectionCoordinate(
        instance_id=instance_id,
        repository_path=repository_path,
        git_object_format=object_format,
        git_oid=head.oid,
        semantic_root=head.semantic_root.tagged,
        generation_root=head.generation_root.tagged,
        compiler=compiler,
    )
    if publication_directory is None:
        # These repository bindings are also checked by the serving assembler.
        if ledger.object_format() != object_format or ledger.read_main() != head.oid:
            raise SettlementIntegrityError("verified history differs from the ledger head")
        return RecoveredInstanceState(genesis, head, recovered_history, coordinate, projection=None)
    # The whole-object-store scan runs only when a generation was left in flight
    # (or has never run on this ledger); a clean stop leaves nothing to collect.
    # Writers are held off for the scan; while one is in flight it waits.
    if is_previewing():
        # The cleanup below holds a lock file it may create; a preview only
        # asks whether a collection is due, and refuses if one is.
        if ledger.unaccepted_cleanup_due() is not None:
            refuse_write_while_previewing("instance recovery")
    else:
        _collect_unaccepted(
            ledger,
            history=recovered_history,
            repository_path=repository_path,
            object_format=object_format,
            instance_id=instance_id,
            bodies=bodies,
            laws=laws,
            promotion_verifier=promotion_verifier,
            producer_receipt_resolver=producer_receipt_resolver,
            query_facts_builder=query_facts_builder,
        )
    _clean_unaccepted_publications(
        ledger,
        history=recovered_history,
        instance_id=instance_id,
        object_format=object_format,
        publication_directory=publication_directory,
    )
    _clean_torn_projection_files(publication_directory)
    if head.sequence > 0:
        # Only the generations this process actually replayed can have a torn
        # note: a checkpointed prefix was noted when it was accepted, and its
        # notes are re-checked whenever a genesis-rooted replay runs.
        for generation in recovered_history[replayed_from:]:
            if ledger.read_generation_note(generation.oid) is None:
                refuse_write_while_previewing("instance recovery")
                ledger.write_recovered_generation_note(
                    generation.oid,
                    render_generation_descriptor(generation.descriptor),
                )
    projection = _projection_for_head(
        ledger,
        coordinate=coordinate,
        history=recovered_history,
        publication_directory=publication_directory,
        bodies=bodies,
    )
    _repair_serving(
        publication_directory,
        coordinate=coordinate,
        projection=projection,
    )
    if witness is not None:
        _repair_witness(
            recovered_history,
            instance_id=instance_id,
            object_format=object_format,
            witness=witness,
        )
    if checkpoint is not None and checkpoint_directory is not None:
        # Written last, after every repair has succeeded: a checkpoint may only
        # ever summarize a coordinate this process fully brought into service.
        write_checkpoint(checkpoint_directory, checkpoint, verified=True)
    return RecoveredInstanceState(
        genesis=genesis,
        head=head,
        history=recovered_history,
        coordinate=coordinate,
        projection=projection,
    )


__all__ = [
    "RecoveredGeneration",
    "RecoveredInstanceState",
    "recover_instance",
]
