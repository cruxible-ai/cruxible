"""Atomic ClaimType succession over the complete reverse-pin closure."""

from __future__ import annotations

import heapq
import json
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime
from typing import Annotated, Literal, NoReturn, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from cruxible_client.contracts import SemanticFieldDelta
from cruxible_client.contracts.artifacts import (
    ArtifactIdentity,
    ArtifactLifecycle,
)
from cruxible_client.contracts.authoring_landing import AuthoringAccept
from cruxible_client.contracts.canonical import (
    Sha256Value,
    pretty_canonical_bytes,
    typed_digest,
)
from cruxible_client.contracts.claim_types import (
    ClaimType,
    claim_type_digest,
    claim_type_path,
    parse_claim_type,
    render_claim_type,
)
from cruxible_client.contracts.claims import (
    ClaimArtifact,
    ClaimRetirementAttribution,
    ClaimRetirementReason,
    ClaimStatement,
    parse_claim,
    render_claim,
)
from cruxible_client.contracts.codes import CurrentCode
from cruxible_client.contracts.errors import CruxibleError, FormatError
from cruxible_client.contracts.query.definitions import QUERY_DEFINITION_FORMATS
from cruxible_client.contracts.semantic_delta import semantic_field_delta
from cruxible_core.claims.artifact_references import (
    movable_references,
    move_references,
    reference_fields,
)
from cruxible_core.claims.claim_type_inputs import (
    ClaimTypeInputRecord,
    ClaimTypeProposalLintV1,
    lint_claim_type_input,
    lower_claim_type_input,
)
from cruxible_core.claims.closure import (
    ArtifactDependencyStateV1,
    SelectedReverseNeighbors,
    is_provenance_pin,
    parse_dependency_artifact,
    reverse_pin_closure,
    selected_reverse_neighbors,
)
from cruxible_core.derived.derived_state import CandidateTree, fork_tree
from cruxible_core.indexes.projection import AcceptedCoordinate
from cruxible_core.proposals.proposals import (
    AuthenticatedActor,
    ProposalAdmissionRequest,
    evaluate_proposal_tree,
    validate_proposal_tree,
)
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.authoring.documents import (
    ProposalInspection,
)
from cruxible_core.storage.read_positions import PositionedBodies

CLAIM_TYPE_MIGRATION_DOMAIN = "playbill-claim-type-migration-v1"


class _StrictMigrationModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


MigrationInputDisposition: TypeAlias = Literal["successor", "retire"]
MigrationResultDisposition: TypeAlias = Literal["successor", "retire"]


class ClaimTypeDependentDisposition(_StrictMigrationModel):
    tag: Literal["playbill-claim-type-dependent-disposition-v3"] = (
        "playbill-claim-type-dependent-disposition-v3"
    )
    identity: ArtifactIdentity
    disposition: MigrationInputDisposition
    successor: dict[str, object] | None = None
    claim_retirement_reason: ClaimRetirementReason | None = None
    claim_effective_until: datetime | None = None

    @field_validator("claim_effective_until")
    @classmethod
    def _effective_until(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("claim_effective_until must be timezone-aware")
        return value


class ClaimTypeMigrationRequest(_StrictMigrationModel):
    tag: Literal["playbill-claim-type-migration-request-v3"] = (
        "playbill-claim-type-migration-request-v3"
    )
    mode: Literal["preflight", "submit"]
    successor: ClaimTypeInputRecord | ClaimType
    dependents: tuple[ClaimTypeDependentDisposition, ...] = ()
    #: A submitted migration lands when policy and the caller allow, as a change
    #: set does; ``never`` keeps the proposal.
    accept: AuthoringAccept = "if_allowed"

    @field_validator("dependents")
    @classmethod
    def _dependents(
        cls,
        value: tuple[ClaimTypeDependentDisposition, ...],
    ) -> tuple[ClaimTypeDependentDisposition, ...]:
        identities = tuple(item.identity.qualified for item in value)
        if identities != tuple(sorted(set(identities), key=lambda item: item.encode("utf-8"))):
            raise ValueError("migration dependents must be UTF-8 byte-sorted and unique")
        return value


class ClaimTypeMigrationWarningV1(_StrictMigrationModel):
    code: Annotated[Literal["cruxible.claim_type.invalidation_deprecated"], CurrentCode]
    field_path: str
    repair_operation: Annotated[Literal["cruxible.claim_type.migrate"], CurrentCode] = (
        "cruxible.claim_type.migrate"
    )


class ClaimTypeMigrationInventoryItemV1(_StrictMigrationModel):
    identity: ArtifactIdentity
    path: str
    artifact_kind: str
    current_artifact_digest: str
    triggering_identity: ArtifactIdentity
    dependency_edge_role: str
    permitted_dispositions: tuple[MigrationResultDisposition, ...]
    diagnostics: tuple[str, ...] = ()


class ClaimTypeMigrationPreflightV1(_StrictMigrationModel):
    tag: Literal["playbill-claim-type-migration-preflight-v1"] = (
        "playbill-claim-type-migration-preflight-v1"
    )
    coordinate: AcceptedCoordinate
    successor_artifact_digest: str
    semantic_delta: tuple[SemanticFieldDelta, ...]
    dependents: tuple[ClaimTypeMigrationInventoryItemV1, ...]
    warnings: tuple[ClaimTypeMigrationWarningV1, ...] = ()
    lint: ClaimTypeProposalLintV1 | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )


class ClaimTypeMigrationDisposition(_StrictMigrationModel):
    identity: ArtifactIdentity
    disposition: MigrationResultDisposition
    claim_retirement_reason: ClaimRetirementReason | None = None
    claim_effective_until: datetime | None = None


class ClaimTypeMigrationResult(_StrictMigrationModel):
    tag: Literal["playbill-claim-type-migration-result-v3"] = (
        "playbill-claim-type-migration-result-v3"
    )
    operation_digest: str
    semantic_delta: tuple[SemanticFieldDelta, ...]
    dependents: tuple[ClaimTypeMigrationDisposition, ...]
    proposal: ProposalInspection
    warnings: tuple[ClaimTypeMigrationWarningV1, ...] = ()
    lint: ClaimTypeProposalLintV1 | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )


ClaimTypeMigrationResponse: TypeAlias = ClaimTypeMigrationPreflightV1 | ClaimTypeMigrationResult


class ClaimTypeMigrationError(FormatError):
    code = "cruxible.claim_type.migration_invalid"


class ClaimTypeMigrationDependentSetMismatch(ClaimTypeMigrationError):
    code = "cruxible.claim_type.migration_dependent_set_mismatch"


class ClaimTypeMigrationDependentInvalid(ClaimTypeMigrationError):
    code = "cruxible.claim_type.migration_dependent_invalid"

    def __init__(
        self,
        message: str,
        *,
        law_code: str | None = None,
        dependent_identity: str | None = None,
        dependent_path: str | None = None,
    ) -> None:
        super().__init__(message)
        self.law_code = law_code
        self.dependent_identity = dependent_identity
        self.dependent_path = dependent_path


class ClaimTypeMigrationIncomplete(ClaimTypeMigrationError):
    code = "cruxible.claim_type.migration_incomplete"


def _current_generation_timestamp(instance: PlaybillInstance) -> str:
    record = instance.accepted_history()[-1].record
    if record is None:
        raise ClaimTypeMigrationError(
            f"{ClaimTypeMigrationError.code}: no accepted ClaimType can exist at genesis"
        )
    return record.candidate.timestamp


def resolve_claim_type_succession(
    tree: Mapping[str, bytes],
    value: ClaimTypeInputRecord | ClaimType,
) -> tuple[str, ClaimType, ClaimType]:
    """Resolve one ClaimType succession against the tree it is written onto.

    Public because two roads author the same succession -- the standalone
    `/claim-types/proposals` migration and the change-set succession member --
    and a second implementation of "what succeeds what" is a second law. `tree`
    is whatever that road writes onto: the accepted tree for the standalone
    route, the staged tree for a change set, which is the accepted tree as that
    set's definition members left it. Defining a ClaimType and succeeding it in
    one set is not one of the shapes this resolves: both members author the same
    path, so the set refuses on member-path ownership before reaching here.
    """

    successor = (
        value if isinstance(value, ClaimType) else lower_claim_type_input(value, tree=dict(tree))
    )
    if any(
        pin.role == "predecessor" and pin.target == successor.identity for pin in successor.pins
    ):
        raise ClaimTypeMigrationError(
            f"{ClaimTypeMigrationError.code}: predecessor succession is machine-owned; "
            "remove the hand-authored $.successor.pins predecessor entry"
        )
    path = claim_type_path(successor.predicate)
    predecessor_content = tree.get(path)
    if predecessor_content is None:
        raise ClaimTypeMigrationError(
            f"{ClaimTypeMigrationError.code}: migration requires an accepted predecessor"
        )
    predecessor = parse_claim_type(predecessor_content, path=path)
    from cruxible_client.contracts.claim_type_inputs import (
        refuse_added_family_rules,
        refuse_added_per_file_rules,
    )

    for refuse in (refuse_added_per_file_rules, refuse_added_family_rules):
        refuse(
            successor.predicate,
            successor.evidence_admission_policy,
            predecessor.evidence_admission_policy,
        )
    if successor.identity != predecessor.identity:
        raise ClaimTypeMigrationError(
            f"{ClaimTypeMigrationError.code}: successor changes ClaimType identity"
        )
    if successor.lifecycle.predecessor_digest != claim_type_digest(predecessor).tagged:
        raise ClaimTypeMigrationError(
            f"{ClaimTypeMigrationError.code}: successor does not pin the current ClaimType"
        )
    return path, predecessor, successor


def _include_migration_dependent(
    *,
    artifact_kind: str,
    lifecycle_state: str,
) -> bool:
    """Include the live closure plus retired Claims whose law evidence is still read."""

    return lifecycle_state == "live" or artifact_kind == "claim"


def claim_type_migration_inventory(
    tree: Mapping[str, bytes],
    *,
    root: ArtifactIdentity,
    by_name: bool = False,
    selected: SelectedReverseNeighbors | None = None,
) -> tuple[ClaimTypeMigrationInventoryItemV1, ...]:
    """Return the live reverse-pin closure plus its retired Claim members.

    Public for the reason `resolve_claim_type_succession` is: the closure a
    succession owes is computed over the tree that succession is written onto,
    which for a change set is the staged tree -- the accepted tree as that set's
    own definition members left it, so a definition this set writes is read at
    its staged bytes. Sibling Claims are not in that tree: they lower after the
    succession, under the successor.
    """

    try:
        closure = reverse_pin_closure(
            tree,
            root=root,
            by_name=by_name,
            selected=selected,
            include=lambda state: _include_migration_dependent(
                artifact_kind=state.artifact_kind,
                lifecycle_state=state.lifecycle.state,
            ),
        )
    except ValueError as exc:
        raise ClaimTypeMigrationIncomplete(f"{ClaimTypeMigrationIncomplete.code}: {exc}") from exc
    return tuple(
        ClaimTypeMigrationInventoryItemV1(
            identity=item.state.identity,
            path=item.state.path,
            artifact_kind=item.state.artifact_kind,
            current_artifact_digest=item.state.artifact_digest,
            triggering_identity=item.triggering_identity,
            dependency_edge_role=item.dependency_edge_roles[0],
            permitted_dispositions=(
                ("successor",)
                if item.state.artifact_kind == "document" or item.state.lifecycle.state == "retired"
                else ("retire", "successor")
            ),
        )
        for item in closure
    )


def _replace_exact_digests(value: object, replacements: Mapping[str, str]) -> object:
    if isinstance(value, str):
        return replacements.get(value, value)
    if isinstance(value, list):
        return [_replace_exact_digests(item, replacements) for item in value]
    if isinstance(value, dict):
        return {key: _replace_exact_digests(item, replacements) for key, item in value.items()}
    return value


def _canonical_successor_bytes(
    *,
    current: ArtifactDependencyStateV1,
    content: bytes,
    disposition: MigrationResultDisposition,
    replacements: Mapping[str, str],
    supplied: dict[str, object] | None,
    supplied_content: bytes | None = None,
    successor_type: ClaimType | None,
    claim_retirement_reason: ClaimRetirementReason | None = None,
    claim_effective_until: datetime | None = None,
    typed_references: bool = False,
    move_graphs: bool = False,
) -> bytes:
    """Return the exact successor bytes one dependent takes under its disposition.

    ``move_graphs`` (a kit install) carries a Procedure dependent
    through its typed graph (``move_references``); otherwise re-pointing one is
    authoring and refuses.

    `supplied_content` is already-canonical successor bytes another authoring
    pass produced -- the change set's `re_author` disposition, where the whole
    successor is a sibling Claim member this same intent lowers. It takes the
    same identity, predecessor and lifecycle checks as hand-supplied `supplied`
    payloads; only the rendering step is skipped, because re-rendering bytes
    that a Claim renderer already produced could only disagree with them.
    """

    if supplied_content is not None and supplied is not None:
        raise ClaimTypeMigrationDependentInvalid(
            f"{ClaimTypeMigrationDependentInvalid.code}: a dependent takes one successor, "
            "not both authored bytes and a supplied payload"
        )
    if disposition == "retire" and current.artifact_kind == "document":
        raise ClaimTypeMigrationDependentInvalid(
            f"{ClaimTypeMigrationDependentInvalid.code}: Document has no retired v1 state"
        )
    if current.artifact_kind != "claim" and (
        claim_retirement_reason is not None or claim_effective_until is not None
    ):
        raise ClaimTypeMigrationDependentInvalid(
            f"{ClaimTypeMigrationDependentInvalid.code}: retirement attribution fields are "
            "Claim-only"
        )
    if current.artifact_kind == "claim":
        current_claim = parse_claim(content, path=current.path)
        if current.lifecycle.state == "live" and disposition == "retire":
            if claim_retirement_reason is None:
                raise ClaimTypeMigrationDependentInvalid(
                    "cruxible.claim.retirement_reason_required: live Claim retirement "
                    "requires claim_retirement_reason"
                )
            if supplied is not None:
                raise ClaimTypeMigrationDependentInvalid(
                    f"{ClaimTypeMigrationDependentInvalid.code}: attributed Claim retirement "
                    "successor bytes are machine-owned"
                )
            if successor_type is None:
                raise ClaimTypeMigrationIncomplete(
                    f"{ClaimTypeMigrationIncomplete.code}: a retired Claim needs its ClaimType"
                )
            successor_digest = claim_type_digest(successor_type).tagged
            try:
                statement = ClaimStatement.model_validate(
                    {
                        **current_claim.statement.model_dump(mode="python"),
                        "claim_type_digest": successor_digest,
                        **(
                            {}
                            if claim_effective_until is None
                            else {"effective_until": claim_effective_until}
                        ),
                    }
                )
            except ValidationError as exc:
                raise ClaimTypeMigrationDependentInvalid(
                    f"{ClaimTypeMigrationDependentInvalid.code}: claim_effective_until "
                    "produces an invalid Claim effective interval"
                ) from exc
            # Provenance pins (capture-contract, based-on, line, procedure, provider)
            # record exact historical referents and are never rewritten when a Claim
            # retires (a retirement may update a Claim-target pin only when that
            # target itself retires in the same ChangeSet, e.g. derived-from).
            pins = tuple(
                pin
                if is_provenance_pin("claim", pin.role)
                else pin.model_copy(
                    update={
                        "artifact_digest": replacements.get(
                            pin.artifact_digest, pin.artifact_digest
                        )
                    }
                )
                for pin in current_claim.pins
            )
            retired = ClaimArtifact(
                identity=current_claim.identity,
                statement=statement,
                backing=current_claim.backing,
                pins=pins,
                lifecycle=ArtifactLifecycle(
                    state="retired",
                    predecessor_digest=current.artifact_digest,
                ),
                retirement=ClaimRetirementAttribution(reason=claim_retirement_reason),
            )
            return render_claim(retired)
        if claim_retirement_reason is not None or claim_effective_until is not None:
            raise ClaimTypeMigrationDependentInvalid(
                f"{ClaimTypeMigrationDependentInvalid.code}: retirement attribution is valid "
                "only for a live Claim retire disposition"
            )
    if supplied_content is not None:
        payload = None
    elif supplied is None:
        payload = (
            move_references(current.path, json.loads(content), replacements)
            if typed_references
            else _replace_exact_digests(json.loads(content), replacements)
        )
        if not isinstance(payload, dict):
            raise ClaimTypeMigrationDependentInvalid(
                f"{ClaimTypeMigrationDependentInvalid.code}: dependent is not an envelope"
            )
        if current.artifact_kind == "document":
            lifecycle = payload.get("lifecycle")
            if not isinstance(lifecycle, dict) or not isinstance(lifecycle.get("revision"), int):
                raise ClaimTypeMigrationDependentInvalid(
                    f"{ClaimTypeMigrationDependentInvalid.code}: Document lifecycle is malformed"
                )
            lifecycle["revision"] += 1
            payload["predecessor_digest"] = current.artifact_digest
        else:
            payload["lifecycle"] = {
                "state": (
                    "retired"
                    if current.lifecycle.state == "retired" or disposition == "retire"
                    else "live"
                ),
                "predecessor_digest": current.artifact_digest,
            }
        if current.artifact_kind == "procedure" and not move_graphs:
            # A Procedure graph's pins are bound into its definition digest and,
            # for source Procedures, into the retained source: re-pointing them
            # is authoring, not migration.
            raise ClaimTypeMigrationDependentInvalid(
                f"{ClaimTypeMigrationDependentInvalid.code}: automatic migration of Procedure "
                f"dependent {current.identity.qualified} is not supported; supply an explicit "
                "successor"
            )
    else:
        payload = supplied
    try:
        if supplied_content is not None:
            candidate = supplied_content
        elif current.artifact_tag in QUERY_DEFINITION_FORMATS:
            from cruxible_client.contracts.query.definitions import (
                QueryDefinition,
                render_query_definition,
            )

            candidate = render_query_definition(QueryDefinition.model_validate(payload))
        elif current.artifact_tag == "cruxible-procedure-v4":
            from cruxible_client.contracts.procedures.artifacts import (
                ProcedureArtifact,
                render_procedure,
            )

            candidate = render_procedure(ProcedureArtifact.model_validate(payload))
        elif current.artifact_kind == "procedure-mandate":
            from cruxible_client.contracts.procedure_mandates import (
                ProcedureMandate,
                render_procedure_mandate,
            )

            candidate = render_procedure_mandate(ProcedureMandate.model_validate(payload))
        elif current.artifact_kind == "line":
            from cruxible_client.contracts.procedures.line_specs import (
                LineSpec,
                render_line_spec,
            )

            candidate = render_line_spec(LineSpec.model_validate(payload))
        else:
            candidate = pretty_canonical_bytes(payload)
        parsed = parse_dependency_artifact(current.path, candidate)
    except (CruxibleError, TypeError, ValueError) as exc:
        raise ClaimTypeMigrationDependentInvalid(
            f"{ClaimTypeMigrationDependentInvalid.code}: supplied successor is invalid for "
            f"{current.identity.qualified}"
        ) from exc
    if parsed is None or parsed.identity != current.identity:
        raise ClaimTypeMigrationDependentInvalid(
            f"{ClaimTypeMigrationDependentInvalid.code}: successor changes dependent identity"
        )
    if parsed.lifecycle.predecessor_digest != current.artifact_digest:
        raise ClaimTypeMigrationDependentInvalid(
            f"{ClaimTypeMigrationDependentInvalid.code}: successor lacks exact predecessor"
        )
    expected_state = (
        "retired" if current.lifecycle.state == "retired" or disposition == "retire" else "live"
    )
    if parsed.lifecycle.state != expected_state:
        raise ClaimTypeMigrationDependentInvalid(
            f"{ClaimTypeMigrationDependentInvalid.code}: successor lifecycle disagrees "
            "with disposition"
        )
    return candidate


def _dependency_order(
    tree: Mapping[str, bytes],
    by_identity: Mapping[str, ClaimTypeMigrationInventoryItemV1],
) -> Iterator[tuple[str, ArtifactDependencyStateV1]]:
    """Yield each closure member once, after every member it pins.

    Among the members whose pinned members are all settled, the smallest
    identity (by UTF-8 bytes) goes next, so the order is the one deterministic
    topological order. One pass: each member is parsed once and its waiting set
    shrinks as the members it pins settle, instead of rescanning the whole
    remainder after every member. A member that can never be settled is a cycle.
    """

    current: dict[str, ArtifactDependencyStateV1] = {}
    for identity, row in by_identity.items():
        state = parse_dependency_artifact(row.path, tree[row.path])
        if state is None:
            raise ClaimTypeMigrationIncomplete(
                f"{ClaimTypeMigrationIncomplete.code}: inventory member disappeared"
            )
        current[identity] = state
    waiting = {
        identity: {
            pin.target.qualified
            for pin in state.pins
            if not is_provenance_pin(state.artifact_kind, pin.role)
        }
        & by_identity.keys()
        for identity, state in current.items()
    }
    pinned_by: dict[str, list[str]] = {}
    for identity, targets in waiting.items():
        for target in targets:
            pinned_by.setdefault(target, []).append(identity)
    ready = [
        (identity.encode("utf-8"), identity) for identity, targets in waiting.items() if not targets
    ]
    heapq.heapify(ready)
    settled = 0
    while ready:
        _key, identity = heapq.heappop(ready)
        yield identity, current[identity]
        settled += 1
        for dependent in pinned_by.get(identity, ()):
            targets = waiting[dependent]
            targets.discard(identity)
            if not targets:
                heapq.heappush(ready, (dependent.encode("utf-8"), dependent))
    if settled != len(current):
        raise ClaimTypeMigrationIncomplete(
            f"{ClaimTypeMigrationIncomplete.code}: dependent closure contains a cycle"
        )


def _operation_digest(
    *,
    actor_id: str,
    coordinate: AcceptedCoordinate,
    successor: ClaimType,
    dependents: tuple[ClaimTypeMigrationDisposition, ...],
) -> str:
    return typed_digest(
        Sha256Value,
        CLAIM_TYPE_MIGRATION_DOMAIN,
        {
            "actor_id": actor_id,
            "current_accepted_coordinate": coordinate.model_dump(mode="json"),
            "normalized_request": {
                "successor": successor.model_dump(mode="json"),
                "dependents": [item.model_dump(mode="json") for item in dependents],
            },
        },
    ).tagged


def build_claim_type_migration_candidate(
    *,
    tree: Mapping[str, bytes],
    type_path: str,
    successor: ClaimType,
    inventory: tuple[ClaimTypeMigrationInventoryItemV1, ...],
    dispositions: tuple[ClaimTypeDependentDisposition, ...],
    authored_successors: Mapping[str, bytes] | None = None,
    historical_procedure_provider: Callable[[str], tuple[str, bytes] | None] | None = None,
) -> tuple[
    CandidateTree,
    tuple[ClaimTypeMigrationDisposition, ...],
    tuple[ClaimTypeMigrationWarningV1, ...],
]:
    """Build one exact ClaimType succession candidate over its whole closure.

    Public so the standalone migration route and the change-set succession
    member build the same candidate from the same code: what a succession does
    to its dependents is one law, and two implementations of it would be two.

    `authored_successors` maps a dependent's qualified identity to successor
    bytes some other authoring pass already produced -- the change set's
    `re_author` disposition, where a sibling Claim member of the same intent is
    the successor. Those bytes take every identity, predecessor and lifecycle
    check a hand-supplied successor takes; the standalone route passes none.
    """

    changed = {type_path: render_claim_type(successor)}
    writes, normalized = build_dependent_closure_candidate(
        tree=tree,
        changed=changed,
        inventory=inventory,
        dispositions=dispositions,
        authored_successors=authored_successors,
        historical_procedure_provider=historical_procedure_provider,
    )
    candidate_tree = fork_tree(tree)
    candidate_tree.update(changed)
    candidate_tree.update(writes)
    return candidate_tree, normalized, ()


def dependent_closure_inventory(
    tree: Mapping[str, bytes],
    *,
    roots: tuple[ArtifactIdentity, ...],
    fixed_paths: frozenset[str],
    by_name: bool = False,
    selected: SelectedReverseNeighbors | None = None,
) -> tuple[ClaimTypeMigrationInventoryItemV1, ...]:
    """The union of several roots' reverse-pin closures over one accepted tree.

    ``fixed_paths`` are paths the caller writes itself (the roots and anything
    else changing in the same set); they are traversed but not returned, so a
    dependent of a fixed path is settled against the caller's bytes.
    """

    owned = None if selected is not None else selected_reverse_neighbors(tree)
    active = selected if selected is not None else owned
    found: dict[str, ClaimTypeMigrationInventoryItemV1] = {}
    try:
        for root in roots:
            for item in claim_type_migration_inventory(
                tree, root=root, by_name=by_name, selected=active
            ):
                if item.path not in fixed_paths:
                    found.setdefault(item.path, item)
    finally:
        if owned is not None:
            owned.close()
    return tuple(found[path] for path in sorted(found))


def _validate_carried_procedure_mandate(
    *,
    path: str,
    content: bytes,
    predecessor_content: bytes,
    predecessor_digest: str,
    tree: Mapping[str, bytes],
    overlay: Mapping[str, bytes],
    historical_procedure_provider: Callable[[str], tuple[str, bytes] | None] | None = None,
) -> None:
    """Revalidate a carried ProcedureMandate against the candidate ClaimTypes, Query and Line."""

    from cruxible_client.contracts.procedure_mandates import (
        AcceptedProcedureMandate,
        ScopedClaimType,
        _target_value_parameter_refusal,
        _value_condition_refusal,
        condition_query_refusal,
        evaluate_procedure_mandate_v2_law,
        parse_procedure_mandate_any,
    )
    from cruxible_client.contracts.procedures.artifacts import (
        AcceptedProcedure,
        parse_procedure,
        procedure_artifact_digest,
        procedure_path,
    )
    from cruxible_client.contracts.procedures.line_specs import (
        AcceptedLineSpec,
        line_spec_digest,
        line_spec_path,
        parse_line_spec,
    )
    from cruxible_client.contracts.query.definitions import (
        AcceptedQueryDefinition,
        parse_query_definition,
        query_definition_digest,
        query_definition_path,
    )
    from cruxible_client.contracts.shapes import claim_value_kind, subject_value_kinds

    mandate = parse_procedure_mandate_any(content, path=path)
    identity = mandate.identity.qualified

    def refuse(code: str, message: str) -> NoReturn:
        raise ClaimTypeMigrationDependentInvalid(
            f"{code}: {message}",
            law_code=code,
            dependent_identity=identity,
            dependent_path=path,
        )

    predecessor = AcceptedProcedureMandate(
        path=path,
        mandate=parse_procedure_mandate_any(predecessor_content, path=path),
        artifact_digest=predecessor_digest,
    )
    line_path = line_spec_path(mandate.line.target.name)
    line_bytes = overlay.get(line_path, tree.get(line_path))
    if line_bytes is None:
        refuse(
            "cruxible.procedure_mandate.line_mismatch",
            "A Mandate must pin an exact candidate Line whose Procedure version is accepted.",
        )
    line_spec = parse_line_spec(line_bytes, path=line_path)
    accepted_line = AcceptedLineSpec(
        path=line_path,
        line=line_spec,
        artifact_digest=line_spec_digest(line_spec).tagged,
    )
    proc_pin = accepted_line.line.procedure
    proc_path = procedure_path(proc_pin.target.name)
    proc_bytes = overlay.get(proc_path, tree.get(proc_path))
    accepted_procedure: AcceptedProcedure | None = None
    if proc_bytes is not None:
        procedure = parse_procedure(proc_bytes, path=proc_path)
        proc_digest = procedure_artifact_digest(procedure).tagged
        if proc_digest == proc_pin.artifact_digest:
            accepted_procedure = AcceptedProcedure(
                path=proc_path,
                procedure=procedure,
                artifact_digest=proc_digest,
            )
    if accepted_procedure is None and historical_procedure_provider is not None:
        found = historical_procedure_provider(proc_pin.artifact_digest)
        if found is not None:
            hist_path, hist_bytes = found
            accepted_procedure = AcceptedProcedure(
                path=hist_path,
                procedure=parse_procedure(hist_bytes, path=hist_path),
                artifact_digest=proc_pin.artifact_digest,
            )
    if accepted_procedure is None and historical_procedure_provider is not None:
        refuse(
            "cruxible.procedure_mandate.line_mismatch",
            "A Mandate must pin an exact candidate Line whose Procedure version is accepted.",
        )

    scoped: dict[ArtifactIdentity, ScopedClaimType] = {}
    for item in mandate.scope:
        ct_path = claim_type_path(item.claim_type.target.name)
        ct_bytes = overlay.get(ct_path, tree.get(ct_path))
        if ct_bytes is None:
            continue
        claim_type = parse_claim_type(ct_bytes, path=ct_path)
        scoped[item.claim_type.target] = ScopedClaimType(
            identity=claim_type.identity,
            artifact_digest=claim_type_digest(claim_type).tagged,
            value=claim_type.value,
            allowed_subject_kinds=claim_type.allowed_subject_kinds,
        )

    condition_query: AcceptedQueryDefinition | None = None
    if mandate.condition is not None:
        q_path = query_definition_path(mandate.condition.query.target.name)
        q_bytes = overlay.get(q_path, tree.get(q_path))
        if q_bytes is not None:
            query = parse_query_definition(q_bytes, path=q_path)
            condition_query = AcceptedQueryDefinition(
                path=q_path,
                query=query,
                artifact_digest=query_definition_digest(query).tagged,
            )

    if accepted_procedure is not None:
        law = evaluate_procedure_mandate_v2_law(
            mandate,
            path=path,
            predecessor=predecessor,
            line=accepted_line,
            procedure=accepted_procedure,
            claim_types=scoped,
            condition_query=condition_query,
        )
        if law.verdict == "refused":
            diagnostic = law.diagnostics[0]
            refuse(diagnostic.code, diagnostic.message)
        return

    if mandate.line.target != accepted_line.line.identity or (
        mandate.line.artifact_digest != accepted_line.artifact_digest
    ):
        refuse(
            "cruxible.procedure_mandate.line_mismatch",
            "A Mandate must pin the exact candidate Line artifact.",
        )
    if (
        mandate.identity != predecessor.mandate.identity
        or mandate.lifecycle.predecessor_digest != predecessor.artifact_digest
    ):
        refuse(
            "cruxible.procedure_mandate.predecessor_mismatch",
            "ProcedureMandate successor identity or predecessor differs.",
        )
    binding_kinds: set[str] = set()
    for item in mandate.scope:
        scoped_type = scoped.get(item.claim_type.target)
        if scoped_type is None or scoped_type.artifact_digest != item.claim_type.artifact_digest:
            refuse(
                "cruxible.procedure_mandate.scope_claim_type_unresolved",
                f"Scope ClaimType {item.claim_type.target.qualified} is not accepted at the "
                "pinned digest.",
            )
        if item.binding_subject_role == "object":
            if claim_value_kind(scoped_type.value) != "subject":
                refuse(
                    "cruxible.procedure_mandate.binding_role_unavailable",
                    f"ClaimType {scoped_type.identity.qualified} has no object Subject to bind.",
                )
            binding_kinds.update(subject_value_kinds(scoped_type.value))
        else:
            binding_kinds.update(scoped_type.allowed_subject_kinds)
    for item in mandate.scope:
        if item.value is not None:
            refusal = _value_condition_refusal(item, scoped[item.claim_type.target])
            if refusal is not None:
                refuse(refusal[0], refusal[1])
    condition = mandate.condition
    if condition is not None:
        if condition_query is None or (
            condition_query.query.identity != condition.query.target
            or condition_query.artifact_digest != condition.query.artifact_digest
        ):
            refuse(
                "cruxible.procedure_mandate.condition_query_unresolved",
                "The condition query is not accepted at the pinned digest.",
            )
        refusal = condition_query_refusal(condition_query.query, condition)
        if refusal is not None:
            refuse(refusal[0], refusal[1])
        refusal = _target_value_parameter_refusal(mandate, condition, condition_query.query, scoped)
        if refusal is not None:
            refuse(refusal[0], refusal[1])
        entry_kinds = set(getattr(condition_query.query.entry, "subject_kinds", ()))
        if not binding_kinds <= entry_kinds:
            refuse(
                "cruxible.procedure_mandate.condition_subject_kinds_uncovered",
                "The condition query must enter at every Subject kind a scoped change can bind: "
                f"missing {', '.join(sorted(binding_kinds - entry_kinds))}.",
            )


def build_dependent_closure_candidate(
    *,
    tree: Mapping[str, bytes],
    changed: Mapping[str, bytes],
    inventory: tuple[ClaimTypeMigrationInventoryItemV1, ...],
    dispositions: tuple[ClaimTypeDependentDisposition, ...],
    authored_successors: Mapping[str, bytes] | None = None,
    move_graphs: bool = False,
    historical_procedure_provider: Callable[[str], tuple[str, bytes] | None] | None = None,
) -> tuple[dict[str, bytes], tuple[ClaimTypeMigrationDisposition, ...]]:
    """Settle the closure of several changed definitions as one generation.

    The multi-root form of `build_claim_type_migration_candidate`, with the
    same per-dependent law: every dependent is read at its ACCEPTED bytes, so
    each takes exactly one successor naming its accepted digest, however many
    changed definitions it pins; its pins move to the final bytes in
    ``changed`` and to the successors of dependents settled before it.

    ``authored_successors`` maps a dependent's qualified identity to canonical
    successor bytes another authoring pass already produced (a change set's
    ``re_author`` disposition).

    ``move_graphs`` also carries (or retires) Procedure dependents, moving their
    pins through their typed graph.
    """

    authored = dict(authored_successors or {})
    by_identity = {item.identity.qualified: item for item in inventory}
    supplied = {item.identity.qualified: item for item in dispositions}
    if set(by_identity) != set(supplied):
        missing = sorted(set(by_identity) - set(supplied), key=lambda item: item.encode("utf-8"))
        extra = sorted(set(supplied) - set(by_identity), key=lambda item: item.encode("utf-8"))
        raise ClaimTypeMigrationDependentSetMismatch(
            f"{ClaimTypeMigrationDependentSetMismatch.code}: missing={missing!r}; "
            f"extra_or_stale={extra!r}"
        )
    unclaimed = sorted(set(authored) - set(by_identity), key=lambda item: item.encode("utf-8"))
    if unclaimed:
        raise ClaimTypeMigrationDependentSetMismatch(
            f"{ClaimTypeMigrationDependentSetMismatch.code}: authored successors name "
            f"non-dependents {unclaimed!r}"
        )
    replacements: dict[str, str] = {}
    for path, content in changed.items():
        before = tree.get(path)
        after = parse_dependency_artifact(path, content)
        if before is None or after is None:
            continue
        current = parse_dependency_artifact(path, before)
        if current is not None and current.artifact_digest != after.artifact_digest:
            replacements[current.artifact_digest] = after.artifact_digest
    writes: dict[str, bytes] = {}
    normalized: dict[str, ClaimTypeMigrationDisposition] = {}
    # The definitions this set writes, overlaid by each settled dependent in
    # turn: maintained as it grows rather than merged again per dependent.
    overlay = dict(changed)
    for identity, current in _dependency_order(tree, by_identity):
        row = by_identity[identity]
        entry = supplied[identity]
        disposition: MigrationResultDisposition = entry.disposition
        if disposition not in row.permitted_dispositions:
            raise ClaimTypeMigrationDependentInvalid(
                f"{ClaimTypeMigrationDependentInvalid.code}: {identity} does not permit "
                f"{disposition}",
                dependent_identity=identity,
                dependent_path=row.path,
            )
        authored_content = authored.pop(identity, None)
        if (
            authored_content is None
            and entry.successor is None
            and not (
                current.artifact_kind == "claim"
                and current.lifecycle.state == "live"
                and disposition == "retire"
            )
        ):
            movable = (
                movable_references(row.path)
                if move_graphs
                else reference_fields(row.path) is not None
            )
            if not movable:
                raise ClaimTypeMigrationDependentInvalid(
                    f"{ClaimTypeMigrationDependentInvalid.code}: {identity} cannot be re-pinned "
                    "automatically; settle it through its own change first",
                    dependent_identity=identity,
                    dependent_path=row.path,
                )
        successor_type = _final_claim_type(tree, overlay, row.path, current)
        content = _canonical_successor_bytes(
            current=current,
            content=tree[row.path],
            disposition=disposition,
            replacements=replacements,
            supplied=entry.successor,
            supplied_content=authored_content,
            successor_type=successor_type,
            claim_retirement_reason=entry.claim_retirement_reason,
            claim_effective_until=entry.claim_effective_until,
            typed_references=True,
            move_graphs=move_graphs,
        )
        if current.artifact_kind == "procedure-mandate":
            _validate_carried_procedure_mandate(
                path=row.path,
                content=content,
                predecessor_content=tree[row.path],
                predecessor_digest=current.artifact_digest,
                tree=tree,
                overlay=overlay,
                historical_procedure_provider=historical_procedure_provider,
            )
        writes[row.path] = content
        overlay[row.path] = content
        successor_state = parse_dependency_artifact(row.path, content)
        if successor_state is None:
            raise ClaimTypeMigrationIncomplete(
                f"{ClaimTypeMigrationIncomplete.code}: successor did not parse"
            )
        replacements[current.artifact_digest] = successor_state.artifact_digest
        normalized[identity] = ClaimTypeMigrationDisposition(
            identity=current.identity,
            disposition=disposition,
            claim_retirement_reason=entry.claim_retirement_reason,
            claim_effective_until=entry.claim_effective_until,
        )
    return writes, tuple(
        normalized[identity]
        for identity in sorted(normalized, key=lambda item: item.encode("utf-8"))
    )


def _final_claim_type(
    tree: Mapping[str, bytes],
    changed: Mapping[str, bytes],
    path: str,
    current: ArtifactDependencyStateV1,
) -> ClaimType | None:
    """The ClaimType a Claim dependent speaks after this set.

    ``changed`` holds everything this set writes so far -- the caller's own
    definitions and the dependents already settled -- ahead of the accepted tree.
    """

    if current.artifact_kind != "claim":
        return None
    predicate = parse_claim(tree[path], path=path).statement.predicate
    type_path = claim_type_path(predicate)
    content = changed.get(type_path, tree.get(type_path))
    if content is None:
        raise ClaimTypeMigrationIncomplete(
            f"{ClaimTypeMigrationIncomplete.code}: {predicate} has no ClaimType"
        )
    return parse_claim_type(content, path=type_path)


def _service_migrate_claim_type(
    instance: PlaybillInstance,
    *,
    request: ClaimTypeMigrationRequest,
    actor: AuthenticatedActor,
) -> ClaimTypeMigrationPreflightV1 | ClaimTypeMigrationResult:
    current = instance.accepted_coordinate()
    coordinate = AcceptedCoordinate.from_internal(current)
    tree = instance.immutable_tree_at(current.git_oid)
    type_path, predecessor, successor = resolve_claim_type_succession(tree, request.successor)
    delta = semantic_field_delta(
        predecessor.model_dump(mode="json"), successor.model_dump(mode="json")
    )
    lint = lint_claim_type_input(instance, request.successor, coordinate=current)
    inventory = claim_type_migration_inventory(tree, root=successor.identity, by_name=True)
    dispositions = request.dependents
    if request.mode == "preflight" and not dispositions:
        dispositions = tuple(
            ClaimTypeDependentDisposition(identity=item.identity, disposition="successor")
            for item in inventory
        )
    candidate_tree, normalized, warnings = build_claim_type_migration_candidate(
        tree=tree,
        type_path=type_path,
        successor=successor,
        inventory=inventory,
        dispositions=dispositions,
        historical_procedure_provider=lambda digest: instance.accepted_artifact_version(
            coordinate, digest, family="procedures/"
        ),
    )
    service = instance.proposal_service()
    timestamp = _current_generation_timestamp(instance)
    validated = validate_proposal_tree(
        candidate_tree,
        limits=service.receive_limits,
        base_tree=tree,
    )
    evaluation = evaluate_proposal_tree(
        base_tree=tree,
        current_tree=tree,
        proposed_tree=validated,
        current=current,
        bodies=PositionedBodies(instance.body_store()),
        timestamp=timestamp,
        rebased=False,
        actor_id=actor.actor_id,
        promotion_verifier=service.promotion_verifier,
        producer_receipt_resolver=service.producer_receipt_resolver,
        query_facts_provider=service.query_facts_provider,
        tree_state_provider=service.tree_state_provider,
        principal_registry_provider=(
            service.principal_registry_provider or instance.accepted_principal_registry
        ),
        retained_tree=instance.immutable_tree_at,
        claim_law_provider=service.claim_law_provider,
        attestation_principal_provider=service.attestation_principal_provider,
        accepted_referents_provider=(
            service.accepted_referents_provider or instance.accepted_referent_coordinates
        ),
        historical_artifact_provider=(
            service.historical_artifact_provider or instance.accepted_artifact_version
        ),
        subject_assignment_authority=service.subject_assignment_authority,
    )
    if evaluation.candidate is None:
        diagnostics = tuple(item.code for item in evaluation.diagnostics)
        raise ClaimTypeMigrationIncomplete(
            f"{ClaimTypeMigrationIncomplete.code}: candidate refused before admission; "
            f"diagnostics={diagnostics!r}"
        )
    if request.mode == "preflight":
        return ClaimTypeMigrationPreflightV1(
            coordinate=AcceptedCoordinate.from_internal(current),
            successor_artifact_digest=claim_type_digest(successor).tagged,
            semantic_delta=delta,
            dependents=inventory,
            warnings=warnings,
            lint=lint if lint.warnings else None,
        )

    operation_digest = _operation_digest(
        actor_id=actor.actor_id,
        coordinate=coordinate,
        successor=successor,
        dependents=normalized,
    )
    target_ref = (
        f"refs/proposals/{actor.actor_id}/claim-type-migration-"
        f"{operation_digest.removeprefix('sha256:')}"
    )
    # A runtime import: the change-control module imports the service layer.
    from cruxible_core.service.change_preview import ChangeMode, refusing_moved_head

    # A migration has no dry_run or at: its preflight is the preview, and the
    # same submit run again evaluates at whatever head it then finds.
    mode = ChangeMode(
        instance,
        previewing=False,
        operation="cruxible.claim-type.migrate",
        describe=f"migrating ClaimType {successor.identity.name}",
        retry_arguments={},
    )
    with refusing_moved_head(instance, mode):
        proposal = instance.proposal_service().submit(
            actor=actor,
            request=ProposalAdmissionRequest(
                target_ref=target_ref,
                proposed_base_oid=current.git_oid,
            ),
            candidate_tree=candidate_tree,
            timestamp=timestamp,
        )
    return ClaimTypeMigrationResult(
        operation_digest=operation_digest,
        semantic_delta=delta,
        dependents=normalized,
        proposal=ProposalInspection(
            proposal=proposal,
            workspace_advertisement=proposal.workspace_advertisement,
            accepted_coordinate=AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
        ),
        warnings=warnings,
        lint=lint if lint.warnings else None,
    )


def service_migrate_claim_type(
    instance: PlaybillInstance,
    *,
    request: ClaimTypeMigrationRequest,
    actor: AuthenticatedActor,
) -> ClaimTypeMigrationResponse:
    """Preflight or submit one complete ClaimType migration changeset."""

    return _service_migrate_claim_type(instance, request=request, actor=actor)


__all__ = [
    "CLAIM_TYPE_MIGRATION_DOMAIN",
    "ClaimTypeDependentDisposition",
    "ClaimTypeMigrationDisposition",
    "ClaimTypeMigrationDependentInvalid",
    "ClaimTypeMigrationDependentSetMismatch",
    "ClaimTypeMigrationError",
    "ClaimTypeMigrationIncomplete",
    "ClaimTypeMigrationInventoryItemV1",
    "ClaimTypeMigrationPreflightV1",
    "ClaimTypeMigrationRequest",
    "ClaimTypeMigrationResponse",
    "ClaimTypeMigrationResult",
    "build_claim_type_migration_candidate",
    "claim_type_migration_inventory",
    "resolve_claim_type_succession",
    "service_migrate_claim_type",
]
