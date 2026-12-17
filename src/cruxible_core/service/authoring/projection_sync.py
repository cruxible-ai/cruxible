"""One currency evaluator for workspace checks and the next repair queue."""

from __future__ import annotations

from collections.abc import Callable, Mapping, MutableMapping, Sequence
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Literal

from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.authoring.models import (
    BlockSyncReadRequest,
    BlockSyncReadResult,
    BlockSyncSuccessorCandidate,
    ProjectionCheckRequest,
    ProjectionCheckResult,
    ProjectionDependencyIssue,
)
from cruxible_client.contracts.canonical import canonical_bytes, file_digest
from cruxible_client.contracts.claim_types import (
    claim_type_digest,
    claim_type_path,
    parse_claim_type,
)
from cruxible_client.contracts.claim_verdicts import ClaimVerdictResult
from cruxible_client.contracts.claims import (
    ClaimArtifact,
    claim_artifact_digest,
    claim_path,
    claim_statement_digest,
    parse_claim,
)
from cruxible_client.contracts.declared_blocks import (
    ProjectionArtifactBacking,
    ProjectionBacking,
    ProjectionBlockStampAny,
    ProjectionClaimBacking,
    ProjectionQueryBacking,
    projection_query_semantic_result_digest,
)
from cruxible_client.contracts.errors import CruxibleError, ProposalIntegrityError
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.query.definitions import QueryEvaluationPolicy
from cruxible_client.contracts.subjects import parse_subject, subject_digest, subject_path
from cruxible_client.contracts.temporal import ensure_utc
from cruxible_core.authoring.registrations import projection_block_registered
from cruxible_core.indexes.projection import AcceptedProjectionCoordinate
from cruxible_core.runtime.instance import PlaybillInstance, accepted_coordinate_at
from cruxible_core.service.discovery.claim_status import claim_resolution_statuses
from cruxible_core.service.discovery.query import _AcceptedQueryFactsRead, evaluate_accepted_query
from cruxible_core.service.discovery.query_definitions import (
    accepted_query_definition,
)
from cruxible_core.service.evidence.evidence import ClaimVerdictReadContext
from cruxible_core.service.floor.projection_lineage import (
    ClaimLineageNode as _ClaimNode,
)
from cruxible_core.service.floor.projection_lineage import (
    path_revisions,
    read_claim_lineages,
)

PROJECTION_VISIBILITY_POLICY = QueryEvaluationPolicy(
    visible_verdicts=("contradicted", "stale", "supported", "uncovered", "unresolved"),
    visible_currency=("current", "not_applicable", "stale"),
    conflict_behavior="surface_conflicts",
)

_LINEAGES: ContextVar[
    tuple[PlaybillInstance, dict[str, dict[str, _ClaimNode] | CruxibleError]] | None
] = ContextVar("block_sync_lineages", default=None)
# A request's lineage resolver: (path, marker Claim, its digest, its bytes) -> nodes.
_NODES: ContextVar[
    tuple[PlaybillInstance, Callable[[str, ClaimArtifact, str, bytes], dict[str, _ClaimNode]]]
    | None
] = ContextVar("block_sync_nodes", default=None)


def _refusal(
    *,
    status: str,
    reason: str,
    detail: str,
    original_artifact_digest: str | None = None,
    candidates: tuple[BlockSyncSuccessorCandidate, ...] = (),
) -> BlockSyncReadResult:
    return BlockSyncReadResult.model_validate(
        {
            "status": status,
            "reason": reason,
            "detail": detail,
            "original_artifact_digest": original_artifact_digest,
            "successor_candidates": [item.model_dump(mode="json") for item in candidates],
        }
    )


def _claim_nodes(instance: PlaybillInstance, *, path: str) -> dict[str, _ClaimNode]:
    prepared = _LINEAGES.get()
    if prepared is not None and prepared[0] is instance and path in prepared[1]:
        cached_nodes = prepared[1][path]
        if isinstance(cached_nodes, CruxibleError):
            raise cached_nodes
        return cached_nodes
    nodes = read_claim_lineages(
        instance, paths=(path,), at=AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    )[path]
    if isinstance(nodes, CruxibleError):
        raise nodes
    return nodes


def _candidate(node: _ClaimNode) -> BlockSyncSuccessorCandidate:
    return BlockSyncSuccessorCandidate(
        identity=node.claim.identity,
        artifact_digest=node.artifact_digest,
        coordinate=node.coordinate,
        generation=node.generation,
    )


def _terminal_node(
    *,
    nodes: dict[str, _ClaimNode],
    original_digest: str,
    preferred_successor_digest: str | None,
) -> _ClaimNode | tuple[BlockSyncSuccessorCandidate, ...]:
    successors: dict[str, dict[str, _ClaimNode]] = {}
    for node in nodes.values():
        predecessor = node.claim.lifecycle.predecessor_digest
        if predecessor is not None:
            successors.setdefault(predecessor, {})[node.artifact_digest] = node
    states: dict[str, int] = {}
    terminals: dict[str, _ClaimNode] = {}

    def visit(digest: str) -> None:
        state = states.get(digest, 0)
        if state == 1:
            raise ProposalIntegrityError("accepted Claim block-sync lineage contains a cycle")
        if state == 2:
            return
        states[digest] = 1
        children = successors.get(digest, {})
        if not children:
            terminals[digest] = nodes[digest]
        else:
            for child_digest in sorted(children, key=lambda item: item.encode("ascii")):
                visit(child_digest)
        states[digest] = 2

    visit(original_digest)
    live = tuple(
        terminals[digest]
        for digest in sorted(terminals, key=lambda item: item.encode("ascii"))
        if terminals[digest].claim.lifecycle.state == "live"
    )
    if preferred_successor_digest is not None:
        selected = tuple(
            node for node in live if node.artifact_digest == preferred_successor_digest
        )
        if len(selected) == 1:
            return selected[0]
    if len(live) > 1:
        return tuple(_candidate(item) for item in live)
    if live:
        return live[0]
    retired = tuple(terminals.values())
    if not retired:
        raise ProposalIntegrityError("accepted Claim block-sync lineage has no terminal")
    return max(retired, key=lambda item: (item.generation, item.artifact_digest))


def _artifact_path(identity: ArtifactIdentity) -> str:
    if identity.kind == "ClaimType":
        return claim_type_path(identity.name)
    subject_kind, separator, subject_id = identity.name.partition("/")
    if identity.kind != "Subject" or not separator:
        raise ValueError("unsupported projection artifact backing identity")
    return subject_path(subject_kind, subject_id)


def _artifact_digest(*, identity: ArtifactIdentity, path: str, raw: bytes) -> str:
    if identity.kind == "ClaimType":
        claim_type = parse_claim_type(raw, path=path)
        if claim_type.identity != identity:
            raise ValueError("ClaimType backing identity does not reproduce")
        return claim_type_digest(claim_type).tagged
    subject = parse_subject(raw, path=path)
    if subject.identity != identity:
        raise ValueError("Subject backing identity does not reproduce")
    return subject_digest(subject).tagged


def _artifact_backing_state(
    instance: PlaybillInstance,
    *,
    stamp_coordinate: AcceptedCoordinate,
    current: AcceptedCoordinate,
    backing: ProjectionArtifactBacking,
) -> ProjectionArtifactBacking | BlockSyncReadResult | None:
    """The artifact backing's current spelling when it moved, ``None`` when it did not."""

    path = _artifact_path(backing.identity)
    original_raw = instance.blob_at(stamp_coordinate.git_oid, path)
    if original_raw is None:
        return _refusal(
            status="refused",
            reason="block_backing_missing",
            detail="the declared artifact backing is absent at the marker coordinate",
        )
    try:
        original_digest = _artifact_digest(identity=backing.identity, path=path, raw=original_raw)
    except (CruxibleError, ValueError):
        return _refusal(
            status="refused",
            reason="block_backing_changed",
            detail="the artifact backing does not reproduce at its declared coordinate",
        )
    if original_digest != backing.artifact_digest:
        return _refusal(
            status="refused",
            reason="block_backing_changed",
            detail="the artifact backing digest does not reproduce at its declared coordinate",
            original_artifact_digest=original_digest,
        )
    current_raw = instance.blob_at(current.git_oid, path)
    if current_raw is None:
        return _refusal(
            status="unsyncable",
            reason="block_backing_missing",
            detail="the governed artifact backing is absent at the current coordinate",
            original_artifact_digest=original_digest,
        )
    try:
        current_digest = _artifact_digest(identity=backing.identity, path=path, raw=current_raw)
    except (CruxibleError, ValueError):
        return _refusal(
            status="unsyncable",
            reason="block_backing_changed",
            detail="the governed artifact backing does not reproduce at the current coordinate",
            original_artifact_digest=original_digest,
        )
    if current_digest == original_digest:
        return None
    return ProjectionArtifactBacking(
        identity=backing.identity,
        artifact_digest=current_digest,
    )


def _claim_backing_state(
    instance: PlaybillInstance,
    *,
    stamp_coordinate: AcceptedCoordinate,
    backing: ProjectionClaimBacking,
    preferred_successor_digest: str | None,
    sources: Mapping[str, bytes] | None = None,
) -> tuple[ProjectionClaimBacking | None, _ClaimNode, str] | BlockSyncReadResult:
    """The Claim backing's terminal spelling, or the typed refusal its lineage earns.

    ``sources``, when given, holds every backing path already read at the marker
    coordinate in one batch; a path it lacks is absent there.
    """

    path = claim_path(backing.identity.name)
    raw = instance.blob_at(stamp_coordinate.git_oid, path) if sources is None else sources.get(path)
    if raw is None:
        return _refusal(
            status="refused",
            reason="block_backing_missing",
            detail="the declared Claim backing is absent at the marker coordinate",
        )
    original = parse_claim(raw, path=path)
    if (
        original.identity != backing.identity
        or claim_statement_digest(original.statement).tagged != backing.statement_digest
    ):
        return _refusal(
            status="refused",
            reason="block_backing_changed",
            detail="the marker backing does not reproduce at its declared coordinate",
        )
    original_digest = claim_artifact_digest(original).tagged
    resolver = _NODES.get()
    nodes = (
        resolver[1](path, original, original_digest, raw)
        if resolver is not None and resolver[0] is instance
        else _claim_nodes(instance, path=path)
    )
    if original_digest not in nodes:
        raise ProposalIntegrityError("accepted Claim block-sync origin disappeared from history")
    terminal = _terminal_node(
        nodes=nodes,
        original_digest=original_digest,
        preferred_successor_digest=preferred_successor_digest,
    )
    if isinstance(terminal, tuple):
        return _refusal(
            status="refused",
            reason="block_successor_ambiguous",
            detail="the accepted Claim lineage has multiple live successor candidates",
            original_artifact_digest=original_digest,
            candidates=terminal,
        )
    if terminal.claim.lifecycle.state != "live":
        return _refusal(
            status="refused",
            reason="block_backing_retired",
            detail="the accepted Claim lineage terminates in retirement",
            original_artifact_digest=original_digest,
        )
    if claim_statement_digest(terminal.claim.statement).tagged == backing.statement_digest:
        return None, terminal, original_digest
    return (
        ProjectionClaimBacking(
            identity=ArtifactIdentity(kind="Claim", name=terminal.claim.identity.name),
            statement_digest=claim_statement_digest(terminal.claim.statement).tagged,
        ),
        terminal,
        original_digest,
    )


_UNSET_REGISTRATIONS: object = object()


class ProjectionCheckContext:
    """Request-scoped reads at one revision and instant, shared across every block."""

    def __init__(
        self,
        instance: PlaybillInstance,
        *,
        coordinate: AcceptedProjectionCoordinate,
        evaluation_time: datetime,
        stamps: Sequence[ProjectionBlockStampAny],
        facts_reader: _AcceptedQueryFactsRead | None = None,
        verdicts_by_identity: MutableMapping[str, ClaimVerdictResult] | None = None,
        resolution_statuses: Mapping[str, str] | None = None,
        backed_states: Mapping[str, tuple[str, bool] | None] | None = None,
        registered_blocks: frozenset[tuple[str, str]] | None | object = _UNSET_REGISTRATIONS,
    ) -> None:
        """``backed_states`` are maintained answers for the live backed Claims, by
        qualified identity: (resolution status, visible under the projection
        policy), as next's facts keep them at this coordinate and instant. A
        backed Claim absent from them is not live. With every answer present
        (none None) the backings' verdicts are not derived here."""

        self.instance = instance
        self.coordinate = coordinate
        self.accepted = AcceptedCoordinate.from_internal(coordinate)
        self.evaluation_time = ensure_utc(evaluation_time)
        with instance.accepted_history_reader(at=self.accepted) as reader:
            location = reader.generation_for_oid(coordinate.git_oid)
            if location is None:
                raise ProposalIntegrityError("selected projection coordinate is not accepted")
            self.generation = location.sequence
        self.facts = facts_reader or _AcceptedQueryFactsRead(instance, coordinate=coordinate)
        # A caller-shared facts read is honored; otherwise each query builds only
        # its referenced predicates' facts, exactly as the served query does.
        self._shared_facts = facts_reader is not None
        self.verdicts = verdicts_by_identity
        self._registered_blocks = registered_blocks
        self.queries: dict[bytes, ProjectionQueryBacking | CruxibleError | ValueError] = {}
        self.statuses: Mapping[str, str] | None = resolution_statuses
        self.visible_claim_ids: frozenset[str] | None = None
        if backed_states is not None and all(state is not None for state in backed_states.values()):
            known = {
                identity: state for identity, state in backed_states.items() if state is not None
            }
            self.statuses = {
                identity.removeprefix("Claim:"): status
                for identity, (status, _visible) in known.items()
            }
            self.visible_claim_ids = frozenset(
                identity for identity, (_status, visible) in known.items() if visible
            )
        self.claim_ids = {
            b.identity.qualified
            for stamp in stamps
            for b in stamp.backing
            if isinstance(b, ProjectionClaimBacking)
        }
        # History retains removed Claims; check present ownership separately,
        # at the same coordinate, without reopening each Claim body.
        self.present_claim_ids: set[str] = set()
        if self.claim_ids:
            with instance.bind_accepted_projection(coordinate) as projection:
                self.present_claim_ids = {
                    identity
                    for identity in self.claim_ids
                    if projection.typed.envelope(identity) is not None
                }
        paths = tuple(
            sorted(
                {
                    claim_path(b.identity.name)
                    for stamp in stamps
                    for b in stamp.backing
                    if isinstance(b, ProjectionClaimBacking)
                }
            )
        )
        # A path with one accepted version ever is, in every generation that
        # holds it, the bytes a marker already pins: its lineage is that one
        # node and needs no history read. Others read only their revisions.
        revisions = path_revisions(instance, paths=paths, at=self.accepted) if paths else {}
        self.single_versions: dict[str, tuple[str, int]] = {}
        for path in paths:
            rows = revisions[path]
            digests = {digest for _sequence, digest in rows if digest is not None}
            if len(digests) == 1 and all(sequence > 0 for sequence, _digest in rows):
                (digest,) = digests
                first = next(sequence for sequence, found in rows if found == digest)
                self.single_versions[path] = (digest, first)
        self.lineages = (
            read_claim_lineages(
                instance,
                paths=tuple(path for path in paths if path not in self.single_versions),
                at=self.accepted,
                defer_errors=True,
            )
            if len(self.single_versions) < len(paths)
            else {}
        )
        self._generation_coordinates: dict[int, AcceptedCoordinate] = {}
        # One answer per (marker coordinate, backing, preferred successor): every
        # block and stamp that repeats a backing shares it.
        self._backing_states: dict[
            tuple[str, str, str, str | None],
            tuple[ProjectionClaimBacking | None, _ClaimNode, str]
            | BlockSyncReadResult
            | CruxibleError
            | ValueError,
        ] = {}
        # One batched read per marker coordinate instead of one per Claim backing.
        paths_by_oid: dict[str, set[str]] = {}
        for stamp in stamps:
            paths_by_oid.setdefault(stamp.declared_coordinate.git_oid, set()).update(
                claim_path(b.identity.name)
                for b in stamp.backing
                if isinstance(b, ProjectionClaimBacking)
            )
        self.backing_sources: dict[str, Mapping[str, bytes]] = {}
        for oid, oid_paths in paths_by_oid.items():
            if not oid_paths:
                continue
            try:
                self.backing_sources[oid] = instance.blobs_at(oid, tuple(sorted(oid_paths)))
            except CruxibleError:
                # An unaccepted marker coordinate is refused per block by `_read`.
                continue

    def _generation_coordinate(self, sequence: int) -> AcceptedCoordinate:
        found = self._generation_coordinates.get(sequence)
        if found is None:
            with self.instance.accepted_history_reader(at=self.accepted) as reader:
                oid = reader.generation(sequence).git_oid
            found = AcceptedCoordinate.from_internal(self.instance.coordinate_for_oid(oid))
            self._generation_coordinates[sequence] = found
        return found

    def _nodes(
        self, path: str, original: ClaimArtifact, original_digest: str, raw: bytes
    ) -> dict[str, _ClaimNode]:
        """The marker Claim's lineage at this request's coordinate."""

        single = self.single_versions.get(path)
        if single is not None:
            digest, first = single
            # Early retained formats index a member by its input bytes' digest.
            if digest in (original_digest, file_digest(raw).tagged):
                return {
                    original_digest: _ClaimNode(
                        original, original_digest, self._generation_coordinate(first), first
                    )
                }
        if path not in self.lineages:
            self.lineages.update(
                read_claim_lineages(
                    self.instance, paths=(path,), at=self.accepted, defer_errors=True
                )
            )
        return _claim_nodes(self.instance, path=path)

    def _backing_state(
        self,
        *,
        declared: AcceptedCoordinate,
        backing: ProjectionClaimBacking,
        preferred_successor_digest: str | None,
    ) -> tuple[ProjectionClaimBacking | None, _ClaimNode, str] | BlockSyncReadResult:
        key = (
            declared.git_oid,
            backing.identity.qualified,
            backing.statement_digest,
            preferred_successor_digest,
        )
        if key not in self._backing_states:
            try:
                self._backing_states[key] = _claim_backing_state(
                    self.instance,
                    stamp_coordinate=declared,
                    backing=backing,
                    preferred_successor_digest=preferred_successor_digest,
                    sources=self.backing_sources.get(declared.git_oid),
                )
            except (CruxibleError, ValueError) as exc:
                self._backing_states[key] = exc
        found = self._backing_states[key]
        if isinstance(found, (CruxibleError, ValueError)):
            raise found
        return found

    def _claim_status(self, identity: ArtifactIdentity) -> str:
        if self.visible_claim_ids is None:
            self._resolve_backed_claims()
        assert self.visible_claim_ids is not None
        if identity.qualified not in self.visible_claim_ids:
            raise ValueError("Claim backing is not visible under the evaluation policy")
        assert self.statuses is not None
        return self.statuses[identity.name]

    def _accepted_subject_paths(self, paths: tuple[str, ...]) -> set[str]:
        """Which of these Subject paths are accepted at this coordinate."""

        present: set[str] = set()
        with self.instance.bind_accepted_projection(self.coordinate) as projection:
            for start in range(0, len(paths), 500):
                chunk = paths[start : start + 500]
                present.update(
                    str(row[0])
                    for row in projection.typed.connection.execute(
                        "SELECT path FROM subjects WHERE path IN ("
                        + ",".join("?" for _ in chunk)
                        + ")",
                        chunk,
                    )
                )
        return present

    def _resolve_backed_claims(self) -> None:
        """Statuses and visibility of every live backed Claim, from their slot verdicts.

        Visibility is the query path's rule -- the statement Subject is accepted,
        and the verdict (in its compat form) and currency are ones the policy
        shows -- applied to the same verdicts the slot derivation computes, so no
        per-Claim query fact rows are built for it.
        """

        from cruxible_client.contracts.claim_verdicts import reported_claim_verdict
        from cruxible_client.contracts.claims import claim_path

        context = ClaimVerdictReadContext(self.instance, self.coordinate)
        wanted = tuple(sorted(self.claim_ids))
        with self.instance.bind_accepted_projection(self.coordinate) as projection:
            connection = projection.typed.connection
            accepted: set[str] = set()
            for start in range(0, len(wanted), 500):
                chunk = wanted[start : start + 500]
                accepted.update(
                    str(row[0])
                    for row in connection.execute(
                        "SELECT identity FROM claims WHERE lifecycle='live' AND identity IN ("
                        + ",".join("?" for _ in chunk)
                        + ")",
                        chunk,
                    )
                )
        identities = tuple(sorted(accepted))
        context.prefetch(tuple(claim_path(item.removeprefix("Claim:")) for item in identities))
        claims = tuple(context.claim(item) for item in identities)
        verdicts: MutableMapping[str, ClaimVerdictResult] = (
            self.verdicts if self.verdicts is not None else {}
        )
        if self.statuses is None or not all(
            claim.identity.qualified in verdicts for claim in claims
        ):
            statuses = claim_resolution_statuses(
                self.instance,
                claims=claims,
                at=self.accepted,
                evaluation_time=self.evaluation_time,
                verdicts_by_identity=verdicts,
                read_context=context,
            )
            if self.statuses is None:
                self.statuses = statuses
        present = self._accepted_subject_paths(
            tuple(sorted({claim.statement.subject.artifact_path for claim in claims}))
        )
        policy = PROJECTION_VISIBILITY_POLICY
        visible = set()
        for claim in claims:
            verdict = verdicts.get(claim.identity.qualified)
            if verdict is None or claim.statement.subject.artifact_path not in present:
                continue
            if (
                reported_claim_verdict(verdict) in policy.visible_verdicts
                and verdict.currency in policy.visible_currency
            ):
                visible.add(claim.identity.qualified)
        self.visible_claim_ids = frozenset(visible)

    def _query(self, backing: ProjectionQueryBacking) -> ProjectionQueryBacking:
        key = canonical_bytes(
            [
                backing.identity.qualified,
                [x.model_dump(mode="json") for x in backing.resolved_parameter_bindings],
            ]
        )
        if key not in self.queries:
            try:
                definition = accepted_query_definition(
                    self.instance, name=backing.identity.name, coordinate=self.coordinate
                )
                result = evaluate_accepted_query(
                    self.instance,
                    definition,
                    facts=self.facts.build if self._shared_facts else None,
                    coordinate=self.coordinate,
                    evaluation_time=self.evaluation_time,
                    parameters={x.name: x.value for x in backing.resolved_parameter_bindings},
                )
                if result.verdict != "completed" or result.truncation.clipped_budgets:
                    raise ValueError("query evaluation was refused or truncated")
                self.queries[key] = backing.model_copy(
                    update={
                        "definition_digest": definition.artifact_digest,
                        "semantic_result_digest": projection_query_semantic_result_digest(result),
                        "declared_evaluation_time": self.evaluation_time,
                    }
                )
            except (CruxibleError, ValueError) as exc:
                self.queries[key] = exc
        value = self.queries[key]
        if isinstance(value, (CruxibleError, ValueError)):
            raise value
        return value

    def read(self, request: BlockSyncReadRequest) -> BlockSyncReadResult:
        token = _LINEAGES.set((self.instance, self.lineages))
        nodes = _NODES.set((self.instance, self._nodes))
        try:
            result = self._read(request)
        finally:
            _NODES.reset(nodes)
            _LINEAGES.reset(token)
        # Detach strips a block the instance no longer publishes; reuse the caller's
        # scoped registration set when provided (fail-closed None never reports unregistered).
        if self._registered_blocks is _UNSET_REGISTRATIONS:
            registered = projection_block_registered(
                self.instance, source_id=request.stamp.source_id, block_id=request.stamp.block_id
            )
        elif self._registered_blocks is None:
            registered = True
        else:
            assert isinstance(self._registered_blocks, frozenset)
            registered = (
                request.stamp.source_id,
                request.stamp.block_id,
            ) in self._registered_blocks
        return result.model_copy(update={"registered": registered})

    def _read(self, request: BlockSyncReadRequest) -> BlockSyncReadResult:
        stamp = request.stamp
        try:
            declared = AcceptedCoordinate.from_internal(
                self.instance.coordinate_for_oid(stamp.declared_coordinate.git_oid)
            )
        except CruxibleError:
            declared = None
        if declared != stamp.declared_coordinate:
            return _refusal(
                status="refused",
                reason="block_workspace_instance_mismatch",
                detail="the marker coordinate is not accepted by the attached instance",
            )
        issues: list[ProjectionDependencyIssue] = []
        moved: list[ProjectionBacking] = []
        current: list[ProjectionBacking] = []
        failures_by_identity: dict[str, BlockSyncReadResult] = {}
        original_digest = None
        current_digest = None
        for backing in stamp.backing:
            try:
                failure = None
                if isinstance(backing, ProjectionQueryBacking):
                    # Verify the definition binding at the origin without replaying an
                    # old observation against today's external availability.
                    origin = accepted_query_definition(
                        self.instance,
                        name=backing.identity.name,
                        coordinate=accepted_coordinate_at(self.instance, declared),
                    )
                    if origin.artifact_digest != backing.definition_digest:
                        issues.append(
                            ProjectionDependencyIssue(
                                identity=backing.identity,
                                status="invalid",
                                reason="block_backing_changed",
                                detail="query definition does not reproduce at its origin",
                            )
                        )
                        continue
                    updated = self._query(backing)
                    current.append(updated)
                    if (updated.definition_digest, updated.semantic_result_digest) != (
                        backing.definition_digest,
                        backing.semantic_result_digest,
                    ):
                        moved.append(updated)
                elif isinstance(backing, ProjectionArtifactBacking):
                    state = _artifact_backing_state(
                        self.instance,
                        stamp_coordinate=declared,
                        current=self.accepted,
                        backing=backing,
                    )
                    if isinstance(state, BlockSyncReadResult):
                        failure = state
                    else:
                        current.append(backing if state is None else state)
                        original_digest = backing.artifact_digest
                        current_digest = (
                            backing.artifact_digest if state is None else state.artifact_digest
                        )
                        if state is not None:
                            moved.append(state)
                else:
                    state_claim = self._backing_state(
                        declared=declared,
                        backing=backing,
                        preferred_successor_digest=request.preferred_successor_digest,
                    )
                    if isinstance(state_claim, BlockSyncReadResult):
                        failure = state_claim
                    else:
                        updated_claim, terminal, original_digest = state_claim
                        # A lineage terminal may have disappeared at the selected revision.
                        if backing.identity.qualified not in self.present_claim_ids:
                            failure = _refusal(
                                status="unsyncable",
                                reason="block_backing_missing",
                                detail="Claim is absent at the selected coordinate",
                            )
                        else:
                            if self._claim_status(terminal.claim.identity) == "overturned":
                                issues.append(
                                    ProjectionDependencyIssue(
                                        identity=backing.identity,
                                        status="stale",
                                        reason="block_backing_overturned",
                                        detail="Claim has been overturned",
                                    )
                                )
                            current.append(backing if updated_claim is None else updated_claim)
                            current_digest = terminal.artifact_digest
                            if updated_claim is not None:
                                moved.append(updated_claim)
                if failure is not None:
                    assert failure.reason is not None
                    kind: Literal["stale", "unchecked", "invalid"] = (
                        "unchecked"
                        if failure.reason == "block_successor_ambiguous"
                        else "stale"
                        if failure.reason == "block_backing_retired"
                        or failure.status == "unsyncable"
                        else "invalid"
                    )
                    issues.append(
                        ProjectionDependencyIssue(
                            identity=backing.identity,
                            status=kind,
                            reason=failure.reason,
                            detail=failure.detail or failure.reason,
                        )
                    )
                    failures_by_identity[backing.identity.qualified] = failure
            except (CruxibleError, ValueError) as exc:
                issues.append(
                    ProjectionDependencyIssue(
                        identity=backing.identity,
                        status="invalid"
                        if isinstance(exc, ProposalIntegrityError)
                        else "unchecked",
                        reason="block_query_unchecked"
                        if isinstance(backing, ProjectionQueryBacking)
                        else "block_backing_missing",
                        detail=str(exc),
                    )
                )
        # Do not discard successful sibling checks when one dependency fails.
        if issues:
            issue = min(issues, key=lambda i: {"invalid": 0, "unchecked": 1, "stale": 2}[i.status])
            failure = failures_by_identity.get(issue.identity.qualified)
            return BlockSyncReadResult(
                status="refused"
                if issue.status == "invalid"
                else "unchecked"
                if issue.status == "unchecked"
                else "unsyncable",
                reason=issue.reason,
                detail=issue.detail,
                issues=tuple(issues),
                moved_backings=tuple(moved),
                current_backings=tuple(current),
                original_artifact_digest=(
                    None if failure is None else failure.original_artifact_digest
                ),
                successor_candidates=(() if failure is None else failure.successor_candidates),
            )
        return BlockSyncReadResult(
            status="successor" if moved else "current",
            coordinate=self.accepted,
            generation=self.generation,
            backing=current[0] if len(current) == 1 else None,
            artifact_digest=current_digest if len(current) == 1 else None,
            original_artifact_digest=original_digest if len(current) == 1 else None,
            current_backings=tuple(current),
            moved_backings=tuple(moved),
        )


def service_read_playbill_block_sync_backing(
    instance: PlaybillInstance, *, request: BlockSyncReadRequest
) -> BlockSyncReadResult:
    context = ProjectionCheckContext(
        instance,
        coordinate=accepted_coordinate_at(instance, request.at),
        evaluation_time=request.evaluation_time or datetime.now(UTC),
        stamps=(request.stamp,),
    )
    return context.read(request)


def service_check_projection_blocks(
    instance: PlaybillInstance, *, request: ProjectionCheckRequest
) -> ProjectionCheckResult:
    instant = request.evaluation_time or datetime.now(UTC)
    context = ProjectionCheckContext(
        instance,
        coordinate=accepted_coordinate_at(instance, request.at),
        evaluation_time=instant,
        stamps=request.stamps,
    )
    return ProjectionCheckResult(
        coordinate=context.accepted,
        evaluation_time=instant,
        results=tuple(context.read(BlockSyncReadRequest(stamp=s)) for s in request.stamps),
    )


__all__ = [
    "ProjectionCheckContext",
    "service_read_playbill_block_sync_backing",
    "service_check_projection_blocks",
]
