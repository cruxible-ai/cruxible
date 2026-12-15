"""Comprehensive service tests for F2.4 safe classified batch-repin (Astra Run 4 rules 1-4)."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.authoring.attestations import LocalEd25519ClaimAttestationSigner
from cruxible_client.authoring.signing import LocalEd25519ApprovalSigner
from cruxible_client.contracts.approval_policy import ApprovalPolicy
from cruxible_client.contracts.artifacts import ArtifactRef
from cruxible_client.contracts.authoring.inputs import (
    ChangeSetInput,
    ClaimTypeInput,
    SubjectKindInput,
    lower_authoring_input,
)
from cruxible_client.contracts.authoring.models import (
    ApprovalPolicyAuthoringPayload,
    AttestationAuthoringPayload,
    AuthoringClaimStatement,
    ChangeSetAuthoringPayload,
    ClaimAuthoringPayload,
    ClaimTypeSuccessionDependent,
    ClaimTypeSuccessionMember,
    SelfSourceBody,
    SourceAuthoringPayload,
)
from cruxible_client.contracts.captures import (
    COORDINATOR_SELF_SOURCE_CAPTURE_CONTRACT,
)
from cruxible_client.contracts.claim_attestations import (
    ClaimAttestation,
    ClaimAttestationAppendRequest,
    ClaimAttestationStatement,
)
from cruxible_client.contracts.claim_types import (
    ClaimEvidenceFreshness,
    ClaimFreshnessDuration,
    ClaimTypeMemberDescription,
    claim_type_path,
    parse_claim_type,
)
from cruxible_client.contracts.claims import (
    BASED_ON_CLAIM_PIN_ROLE,
    SubjectClaimObject,
    claim_artifact_digest,
    claim_path,
    claim_statement_digest,
    parse_claim,
)
from cruxible_client.contracts.errors import ProposalStale
from cruxible_client.contracts.policies import (
    CAPTURE_CONTRACT_REF_ROLE,
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
    ClaimResolutionPolicy,
)
from cruxible_client.contracts.repin import RepinRequest
from cruxible_client.contracts.sources import (
    SnapshotSourceSpec,
    parse_source,
    source_digest,
    source_path,
)
from cruxible_client.contracts.subjects import parse_subject, subject_digest
from cruxible_client.contracts.write import SnapshotEvidence, WriteRequest
from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
from cruxible_core.coverage.contracts import CoverageAccessProfile
from cruxible_core.evidence.claim_reobservations import ReobservationReader
from cruxible_core.governance.keys import GeneratedKeyMaterial
from cruxible_core.indexes.projection import AcceptedCoordinate
from cruxible_core.proposals.proposals import AuthenticatedActor
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.authoring.documents import (
    service_activate_playbill_proposal,
    service_submit_playbill_approval,
)
from cruxible_core.service.authoring.repin import service_playbill_repin
from cruxible_core.service.authoring.write_verbs import WriteCaller, service_playbill_write
from cruxible_core.service.discovery.next import NextRequest, service_playbill_next
from cruxible_core.service.evidence.claim_attestations import service_append_claim_attestation
from cruxible_core.service.proposals.review import service_prepare_playbill_approval
from cruxible_core.storage.cas import BodyAccessContext
from tests.core_support._identity_support import OWNER, identity_claim_type
from tests.core_support._pair_world import (
    APP_EXPOSURE,
    COMPONENT,
    INVENTORY,
    OCCURRENCE,
    VULN,
    accepted,
    create,
    head_tree,
    pair_world,
)
from tests.core_support._support import FIXED_TIMESTAMP, generate_client, initialize_local

ITEM = "acme.item"
STATUS = f"{ITEM}.status"
NOTE = f"{ITEM}.note"
LEVEL = f"{ITEM}.level"
TAGS = f"{ITEM}.tags"
FRESH_FIELD = f"{ITEM}.fresh_field"
TWO_DOMAIN = f"{ITEM}.two_domain"
SHELL_FIELD = f"{ITEM}.shell_field"
SNAPSHOT_FIELD = f"{ITEM}.snapshot_field"

ADMIN_CALLER = WriteCaller(actor=OWNER, may_activate=True, may_approve=True)


def _commit_authoring(
    instance: PlaybillInstance,
    payload: Any,
    *,
    actor: AuthenticatedActor = OWNER,
    timestamp: str | None = None,
) -> None:
    coord = AuthoringIntentCoordinator.for_instance(instance)
    ts = timestamp or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    view = coord.create(actor=actor, payload=payload, canonical_timestamp=ts)
    submitted = coord.submit(view.intent.intent_id, actor=actor)
    assert submitted.status.proposal_id is not None, (
        submitted.status,
        submitted.intent.last_preflight,
    )
    if submitted.status.state == "ready_to_activate":
        receipt = service_activate_playbill_proposal(
            instance,
            proposal_id=submitted.status.proposal_id,
            activated_by=actor.actor_id,
        )
        assert getattr(receipt, "status", None) == "accepted", receipt


def _repin_world(
    tmp_path: Path,
    *,
    cosign: bool = False,
) -> tuple[PlaybillInstance, dict[str, GeneratedKeyMaterial | None]]:
    """Build a test instance with enum, string, many-valued, fresh, shell, and attested types."""

    reviewer: GeneratedKeyMaterial | None = None
    if cosign:
        managed = tmp_path / "managed"
        owner = generate_client(
            tmp_path,
            managed_root=managed,
            principal_id="owner",
            roles=("owner",),
        )
        reviewer = generate_client(
            tmp_path,
            managed_root=managed,
            principal_id="reviewer",
            roles=("reviewer",),
        )
        instance = PlaybillInstance.initialize(
            managed,
            instance_id="inst_repin_cosign",
            client_principals=(owner.principal, reviewer.principal),
            workspace_roots=(tmp_path / "workspace",),
            timestamp=FIXED_TIMESTAMP,
        )
    else:
        instance, owner = initialize_local(tmp_path)

    name_ct = identity_claim_type(
        "name",
        value_type={"type": "string"},
        canonical_form=("trim", "casefold"),
        predicate=f"{ITEM}.name",
        subject_kinds=(ITEM,),
    )
    both_roles_policy = ClaimEvidenceAdmissionPolicy(
        rules=(
            ClaimEvidenceAdmissionRule(
                rule_id="self",
                claim_roles=("normative", "observation"),
                capture_contracts=(
                    ArtifactRef(
                        role=CAPTURE_CONTRACT_REF_ROLE,
                        target=COORDINATOR_SELF_SOURCE_CAPTURE_CONTRACT.identity,
                    ),
                ),
                admission="direct",
                subject_binding="exact_claim_subject",
            ),
        )
    )
    status_ct = identity_claim_type(
        "status",
        value_type={"enum": ["draft", "active", "closed"], "type": "string"},
        canonical_form=None,
        predicate=STATUS,
        subject_kinds=(ITEM,),
    ).model_copy(
        update={
            "permitted_roles": ("normative", "observation"),
            "default_role": "observation",
            "evidence_admission_policy": both_roles_policy,
            "member_descriptions": (
                ClaimTypeMemberDescription(member="active", description="In active use."),
                ClaimTypeMemberDescription(member="closed", description="No longer active."),
                ClaimTypeMemberDescription(member="draft", description="Work in progress."),
            ),
        }
    )
    note_ct = identity_claim_type(
        "note",
        value_type={"type": "string"},
        canonical_form=None,
        predicate=NOTE,
        subject_kinds=(ITEM,),
    ).model_copy(
        update={
            "permitted_roles": ("normative", "observation"),
            "default_role": "observation",
            "evidence_admission_policy": both_roles_policy,
        }
    )
    level_ct = identity_claim_type(
        "level",
        value_type={"kind": "enum", "members": ["low", "medium", "high"], "ordered": True},
        canonical_form=None,
        predicate=LEVEL,
        subject_kinds=(ITEM,),
    )
    tags_ct = identity_claim_type(
        "tags",
        value_type={"type": "string"},
        canonical_form=None,
        cardinality="many",
        predicate=TAGS,
        subject_kinds=(ITEM,),
    )
    fresh_ct = identity_claim_type(
        "fresh_field",
        value_type={"type": "string"},
        canonical_form=None,
        predicate=FRESH_FIELD,
        subject_kinds=(ITEM,),
    ).model_copy(
        update={
            "evidence_freshness": ClaimEvidenceFreshness(
                stale_after=ClaimFreshnessDuration(microseconds=1_000_000),
            )
        }
    )
    two_domain_ct = identity_claim_type(
        "two_domain",
        value_type={"type": "string"},
        canonical_form=None,
        predicate=TWO_DOMAIN,
        subject_kinds=(ITEM,),
    ).model_copy(
        update={
            "resolution_policy": ClaimResolutionPolicy(
                cardinality="one",
                eligible_verdicts=("supported",),
                required_basis_kinds=("signature_verified",),
                require_current=True,
                selector="only_contender",
            ),
        }
    )
    shell_ct = identity_claim_type(
        "shell_field",
        value_type={"type": "string"},
        canonical_form=None,
        predicate=SHELL_FIELD,
        subject_kinds=(ITEM,),
    ).model_copy(update={"referent_sensitivity": "shell"})
    snap_ct = identity_claim_type(
        "snapshot_field",
        value_type={"type": "string"},
        canonical_form=None,
        predicate=SNAPSHOT_FIELD,
        subject_kinds=(ITEM,),
    ).model_copy(
        update={
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(
                rules=(
                    ClaimEvidenceAdmissionRule(
                        rule_id="self-or-workspace",
                        claim_roles=("observation",),
                        capture_contracts=(
                            ArtifactRef(
                                role=CAPTURE_CONTRACT_REF_ROLE,
                                target=COORDINATOR_SELF_SOURCE_CAPTURE_CONTRACT.identity,
                            ),
                        ),
                        capture_contract_families=("workspace_file",),
                        admission="direct",
                        subject_binding="exact_claim_subject",
                    ),
                )
            )
        }
    )
    kind_input = SubjectKindInput(
        kind="subject_kind",
        name=ITEM,
        keys=(f"{ITEM}.name",),
    )
    claim_types = (
        name_ct,
        status_ct,
        note_ct,
        level_ct,
        tags_ct,
        fresh_ct,
        two_domain_ct,
        shell_ct,
        snap_ct,
    )
    change_set = lower_authoring_input(
        ChangeSetInput(
            kind="change_set",
            rationale="Declare repin test vocabulary.",
            members=(
                kind_input,
                *(ClaimTypeInput(kind="claim_type", claim_type=ct) for ct in claim_types),
            ),
        )
    )
    _commit_authoring(instance, change_set)

    if cosign:
        _commit_authoring(
            instance,
            ApprovalPolicyAuthoringPayload(
                approval_policy=ApprovalPolicy(mode="independent_approval_required")
            ),
        )

    return instance, {"owner": owner, "reviewer": reviewer}


def _sign_claim_attestation(
    instance: PlaybillInstance,
    key: GeneratedKeyMaterial,
    claim_id: str,
    root: Path,
    *,
    stance: str = "support",
) -> ClaimAttestation:
    coord = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    tree = instance.tree_at(coord.git_oid)
    claim = parse_claim(tree[claim_path(claim_id)], path=claim_path(claim_id))
    subj_path = claim.statement.subject.artifact_path
    subj_digest = subject_digest(parse_subject(tree[subj_path], path=subj_path)).tagged
    obj_digest = None
    if isinstance(claim.statement.object, SubjectClaimObject):
        obj_path = claim.statement.object.address.artifact_path
        obj_digest = subject_digest(parse_subject(tree[obj_path], path=obj_path)).tagged
    evidence_captures = tuple(
        sorted(
            {c.capture_digest for c in claim.backing.citations if c.role == "evidence"},
            key=lambda item: item.encode("ascii"),
        )
    )
    stmt = ClaimAttestationStatement(
        instance_id=instance.descriptor.instance_id,
        referent_coordinate=coord,
        claim_identity=claim.identity,
        claim_artifact_digest=claim_artifact_digest(claim).tagged,
        claim_statement_digest=claim_statement_digest(claim.statement).tagged,
        subject_shell_digest=subj_digest,
        object_shell_digest=obj_digest,
        attesting_principal_id=key.principal.principal_id,
        signing_key_digest=key.principal.public_key_digest,
        attestation_basis="examined_existing",
        stance=stance,  # type: ignore[arg-type]
        cited_capture_digests=evidence_captures,
        attested_at=datetime.now(UTC),
    )
    signer = LocalEd25519ClaimAttestationSigner.open(
        signer=key.principal.principal_id,
        signing_key_id=key.principal.public_key_digest,
        private_key_path=key.private_key_path,
        expected_public_key=key.principal.public_key,
        forbidden_roots=(root / "workspace", instance.root),
    )
    return signer.sign_claim_attestation_v2(stmt)


def _w(instance: PlaybillInstance, *changes: dict[str, Any], because: str = "Write state.") -> Any:
    return accepted(
        service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {"changes": list(changes), "because": because, "full_ids": True}
            ),
            caller=ADMIN_CALLER,
        )
    )


def _set_claim(
    instance: PlaybillInstance,
    subject: str,
    field: str,
    value: Any,
    *,
    based_on: list[str] | None = None,
    role: str | None = None,
    contend: bool = False,
    evidence: Any = None,
    because: str = "Set claim.",
) -> str:
    change: dict[str, Any] = {
        "op": "set",
        "subject": subject,
        "field": field,
        "value": value,
        "contend": contend,
    }
    if based_on is not None:
        change["based_on"] = based_on
    if role is not None:
        change["role"] = role
    if evidence is not None:
        change["evidence"] = evidence
    outcome = _w(instance, change, because=because)
    return next(
        item.claim.removeprefix("Claim:")
        for item in outcome.changes
        if item.op == "set" and item.claim is not None
    )


def _create_item(instance: PlaybillInstance, name: str) -> str:
    outcome = _w(instance, create("x", ITEM, name), because=f"Create {name}.")
    subj = next(item.subject for item in outcome.changes if item.op == "create")
    assert subj is not None
    return subj


def _read_claim(instance: PlaybillInstance, claim_id: str) -> Any:
    from cruxible_client.contracts.claim_handles import CLAIM_FULL_RE
    from cruxible_core.service.claims.claim_refs import resolve_claim_ref

    bare = claim_id.removeprefix("Claim:")
    full = (
        bare
        if CLAIM_FULL_RE.fullmatch(bare)
        else resolve_claim_ref(
            instance, instance.accepted_coordinate(), bare, require_live=False
        ).claim_id
    )
    path = claim_path(full)
    return parse_claim(head_tree(instance)[path], path=path)


def _based_on_map(instance: PlaybillInstance, claim_id: str) -> dict[str, str]:
    claim = _read_claim(instance, claim_id)
    return {
        pin.target.name: pin.artifact_digest
        for pin in claim.pins
        if pin.role == BASED_ON_CLAIM_PIN_ROLE
    }


def _repin(instance: PlaybillInstance, **kwargs: Any) -> Any:
    kwargs.setdefault("because", "Repin stale based-on pins.")
    kwargs.setdefault("full_ids", True)
    req = RepinRequest(**kwargs)
    return service_playbill_repin(instance, request=req, caller=ADMIN_CALLER)


def _revise_claim_meaning_preserving(
    instance: PlaybillInstance,
    claim_id: str,
    *,
    because: str = "Re-assert same meaning with fresh evidence.",
    role: str | None = None,
    qualifier: str | None = "__KEEP__",
    effective_from: datetime | None = None,
    effective_until: datetime | None = None,
    change_effective: bool = False,
) -> str:
    """Create a real new Claim revision on the same Claim identity with different backing."""

    old = _read_claim(instance, claim_id)
    stmt = old.statement
    new_stmt = AuthoringClaimStatement(
        subject=stmt.subject,
        predicate=stmt.predicate,
        qualifier=stmt.qualifier if qualifier == "__KEEP__" else qualifier,
        object=stmt.object,
        role=role if role is not None else stmt.role,
        effective_from=effective_from if change_effective else stmt.effective_from,
        effective_until=effective_until if change_effective else stmt.effective_until,
    )
    same_statement = (
        new_stmt.qualifier == stmt.qualifier
        and new_stmt.role == stmt.role
        and new_stmt.effective_from == stmt.effective_from
        and new_stmt.effective_until == stmt.effective_until
    )
    replaces = (
        tuple(
            c.citation_id
            for c in old.backing.citations
            if c.origin == "self_source" and c.role == "copy"
        )
        if same_statement
        else ()
    )
    body = f"Updated backing note: {because}".encode()
    payload = ChangeSetAuthoringPayload(
        members=(
            ClaimAuthoringPayload(
                statement=new_stmt,
                rationale=because,
                source=SelfSourceBody(content_base64=base64.b64encode(body).decode("ascii")),
                revises=old.identity.name,
                replaces_citations=replaces,
            ),
        ),
        rationale=because,
    )
    old_digest = claim_artifact_digest(old).tagged
    _commit_authoring(instance, payload)
    new_digest = claim_artifact_digest(_read_claim(instance, claim_id)).tagged
    assert new_digest != old_digest, "meaning-preserving revision must produce a new Claim digest"
    return new_digest


# ---------------------------------------------------------------------------
# Rule 1: Classify meaning as well as value
# ---------------------------------------------------------------------------


def test_rule1_meaning_preserving_repin_all_modes_and_idempotent_retry(tmp_path: Path) -> None:
    instance, _keys = _repin_world(tmp_path)
    up_sub = _create_item(instance, "upstream")
    d1_sub = _create_item(instance, "down-one")
    d2_sub = _create_item(instance, "down-two")
    d3_sub = _create_item(instance, "down-three")

    up_id = _set_claim(instance, up_sub, "status", "active")
    d1_id = _set_claim(instance, d1_sub, "note", "depends 1", based_on=[up_id])
    d2_id = _set_claim(instance, d2_sub, "note", "depends 2", based_on=[up_id])
    d3_id = _set_claim(instance, d3_sub, "note", "depends 3", based_on=[up_id])

    new_up_digest = _revise_claim_meaning_preserving(instance, up_id)

    # Dry-run writes nothing and previews exact classification.
    head_before = instance.accepted_coordinate().git_oid
    preview = _repin(instance, targets=(d1_id,), dry_run=True)
    assert preview.status == "would_accept"
    assert instance.accepted_coordinate().git_oid == head_before
    assert [item.claim for item in preview.repinned] == [d1_id]
    assert preview.repinned[0].repinned_edges[0].classification == "value_unchanged"

    # 1. Repin by Claim ID.
    out1 = _repin(instance, targets=(d1_id,))
    assert out1.status == "accepted"
    assert _based_on_map(instance, d1_id) == {up_id: new_up_digest}

    # 2. Repin by slot (kind/id#field).
    out2 = _repin(instance, targets=(f"{d2_sub}#note",))
    assert out2.status == "accepted"
    assert _based_on_map(instance, d2_id) == {up_id: new_up_digest}

    # 3. Repin by whole Subject ref (mechanical mode).
    out3 = _repin(instance, targets=(d3_sub,))
    assert out3.status == "accepted"
    assert _based_on_map(instance, d3_id) == {up_id: new_up_digest}

    # Retry after acceptance yields unchanged with zero writes.
    head_after = instance.accepted_coordinate().git_oid
    retry = _repin(instance, all_stale=True)
    assert retry.status == "unchanged"
    assert retry.repinned == ()
    assert retry.blocked == ()
    assert instance.accepted_coordinate().git_oid == head_after


def test_rule1_canonical_value_change_requires_unambiguous_claim_target(tmp_path: Path) -> None:
    instance, _keys = _repin_world(tmp_path)
    up_sub = _create_item(instance, "up")
    down_sub = _create_item(instance, "down")

    up_id = _set_claim(instance, up_sub, "status", "draft")
    down_id = _set_claim(instance, down_sub, "note", "judgment", based_on=[up_id])

    # Change upstream canonical value: draft -> active.
    _set_claim(instance, up_sub, "status", "active", because="Promote upstream to active.")
    new_up_digest = claim_artifact_digest(_read_claim(instance, up_id)).tagged

    # Bulk all_stale=True MUST NOT repin value_changed.
    bulk = _repin(instance, all_stale=True)
    assert bulk.status == "unchanged"
    assert bulk.repinned == ()
    assert len(bulk.blocked) == 1
    assert bulk.blocked[0].claim == down_id
    assert bulk.blocked[0].classification == "value_changed"
    assert bulk.blocked[0].edges[0].reason == "canonical_value_changed"

    # Explicit target without allow_value_changed refuses.
    refused_no_flag = _repin(instance, targets=(down_id,))
    assert refused_no_flag.refused
    assert refused_no_flag.refusal is not None
    assert refused_no_flag.refusal.code == "cruxible.repin.value_changed"

    # Whole-Subject expansion with allow_value_changed=True ALWAYS refuses.
    refused_subject = _repin(instance, targets=(down_sub,), allow_value_changed=True)
    assert refused_subject.refused
    assert refused_subject.refusal is not None
    assert refused_subject.refusal.code == "cruxible.repin.value_changed_requires_claim_target"

    # all_stale=True with allow_value_changed=True ALWAYS refuses.
    refused_bulk = _repin(instance, all_stale=True, allow_value_changed=True)
    assert refused_bulk.refused
    assert refused_bulk.refusal is not None
    assert refused_bulk.refusal.code == "cruxible.repin.value_changed_requires_claim_target"

    # from_upstream with allow_value_changed=True ALWAYS refuses.
    refused_from = _repin(instance, from_upstream=up_id, allow_value_changed=True)
    assert refused_from.refused
    assert refused_from.refusal is not None
    assert refused_from.refusal.code == "cruxible.repin.value_changed_requires_claim_target"

    # Multi-Claim slot with allow_value_changed=True refuses as ambiguous.
    _w(
        instance,
        {"op": "add", "subject": down_sub, "field": "tags", "value": "t1", "based_on": [up_id]},
        {"op": "add", "subject": down_sub, "field": "tags", "value": "t2", "based_on": [up_id]},
    )
    refused_multi_slot = _repin(instance, targets=(f"{down_sub}#tags",), allow_value_changed=True)
    assert refused_multi_slot.refused
    assert refused_multi_slot.refusal is not None
    assert refused_multi_slot.refusal.code == "cruxible.repin.value_changed_requires_claim_target"

    # Unambiguous single Claim target with allow_value_changed=True succeeds!
    accepted_out = _repin(instance, targets=(down_id,), allow_value_changed=True)
    assert accepted_out.status == "accepted"
    assert _based_on_map(instance, down_id) == {up_id: new_up_digest}
    assert accepted_out.repinned[0].repinned_edges[0].classification == "value_changed"


def test_rule1_semantic_changes_with_identical_literal_route_to_value_changed(
    tmp_path: Path,
) -> None:
    """Enum member meaning, role, qualifier, and effective interval changes -> value_changed."""

    instance, _keys = _repin_world(tmp_path)
    s_enum_changed = _create_item(instance, "enum-changed")
    s_enum_same = _create_item(instance, "enum-same")
    s_role = _create_item(instance, "role-up")
    s_qual = _create_item(instance, "qual-up")
    s_eff = _create_item(instance, "eff-up")
    d_enum_changed = _create_item(instance, "dep-enum-changed")
    d_enum_same = _create_item(instance, "dep-enum-same")
    d_role = _create_item(instance, "dep-role")
    d_qual = _create_item(instance, "dep-qual")
    d_eff = _create_item(instance, "dep-eff")

    # Upstream Claims before semantic revisions.
    u_active = _set_claim(instance, s_enum_changed, "status", "active")
    u_draft = _set_claim(instance, s_enum_same, "status", "draft")
    u_role = _set_claim(instance, s_role, "note", "same text", role="observation")
    u_qual = _set_claim(instance, s_qual, "note", "same text")
    u_eff = _set_claim(instance, s_eff, "note", "same text")

    # Downstreams pinning each upstream.
    c_enum_changed = _set_claim(instance, d_enum_changed, "note", "j1", based_on=[u_active])
    c_enum_same = _set_claim(instance, d_enum_same, "note", "j2", based_on=[u_draft])
    c_role = _set_claim(instance, d_role, "note", "j3", based_on=[u_role])
    c_qual = _set_claim(instance, d_qual, "note", "j4", based_on=[u_qual])
    c_eff = _set_claim(instance, d_eff, "note", "j5", based_on=[u_eff])

    # 1. Revise ClaimType STATUS changing ONLY the member_description of "active"
    # (leaving "draft" unchanged!), carrying both live Claims u_active and u_draft.
    ct_raw = head_tree(instance)[claim_type_path(STATUS)]
    old_ct = parse_claim_type(ct_raw, path=claim_type_path(STATUS))
    new_ct = old_ct.model_copy(
        update={
            "member_descriptions": (
                ClaimTypeMemberDescription(
                    member="active",
                    description="Production-critical active deployment.",
                ),
                ClaimTypeMemberDescription(member="closed", description="No longer active."),
                ClaimTypeMemberDescription(member="draft", description="Work in progress."),
            ),
            "lifecycle": old_ct.lifecycle.model_copy(update={"predecessor_digest": None}),
        }
    )
    from cruxible_client.contracts.claim_types import claim_type_digest

    old_ct_digest = claim_type_digest(old_ct).tagged
    new_ct = new_ct.model_copy(
        update={
            "lifecycle": old_ct.lifecycle.model_copy(update={"predecessor_digest": old_ct_digest})
        }
    )
    _commit_authoring(
        instance,
        ChangeSetAuthoringPayload(
            members=(
                ClaimTypeSuccessionMember(
                    successor=new_ct,
                    dependents=tuple(
                        sorted(
                            (
                                ClaimTypeSuccessionDependent(
                                    identity=_read_claim(instance, u_active).identity,
                                    disposition="successor",
                                ),
                                ClaimTypeSuccessionDependent(
                                    identity=_read_claim(instance, u_draft).identity,
                                    disposition="successor",
                                ),
                            ),
                            key=lambda dep: dep.identity.qualified.encode("utf-8"),
                        )
                    ),
                ),
            ),
            rationale="Redefine active enum member meaning.",
        ),
    )

    # 2. Revise u_role: same literal, role observation -> normative.
    _revise_claim_meaning_preserving(instance, u_role, role="normative", because="Change role.")
    # 3. Revise u_qual: same literal, qualifier None -> "prod".
    _revise_claim_meaning_preserving(
        instance, u_qual, qualifier="prod", because="Narrow qualifier."
    )
    # 4. Revise u_eff: same literal, effective interval added.
    now = datetime.now(UTC)
    _revise_claim_meaning_preserving(
        instance,
        u_eff,
        effective_from=now - timedelta(hours=1),
        effective_until=now + timedelta(days=7),
        change_effective=True,
        because="Add effective window.",
    )

    # Run bulk all_stale=True:
    # ONLY c_enum_same (whose pinned enum member "draft" kept identical meaning) may repin!
    # All four semantic-change downstreams MUST be blocked as value_changed!
    bulk = _repin(instance, all_stale=True)
    assert bulk.status == "accepted"
    assert [item.claim for item in bulk.repinned] == [c_enum_same]
    blocked_by_id = {item.claim: item for item in bulk.blocked}
    assert set(blocked_by_id) == {c_enum_changed, c_role, c_qual, c_eff}
    assert blocked_by_id[c_enum_changed].classification == "value_changed"
    assert blocked_by_id[c_enum_changed].edges[0].reason == "enum_member_meaning_changed"
    assert blocked_by_id[c_role].edges[0].reason == "role_changed"
    assert blocked_by_id[c_qual].edges[0].reason == "qualifier_changed"
    assert blocked_by_id[c_eff].edges[0].reason == "effective_interval_changed"


def test_rule1_retired_contested_nonsupported_and_unverified_always_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance, _keys = _repin_world(tmp_path)
    s_ret = _create_item(instance, "up-ret")
    s_con = _create_item(instance, "up-con")
    s_unv = _create_item(instance, "up-unv")
    s_d = _create_item(instance, "down-grp")

    u_ret = _set_claim(instance, s_ret, "note", "will retire")
    u_con = _set_claim(instance, s_con, "note", "contender A")
    u_unv = _set_claim(instance, s_unv, "note", "history check")

    d_ret = _set_claim(instance, _create_item(instance, "d-ret"), "note", "x", based_on=[u_ret])
    d_con = _set_claim(instance, _create_item(instance, "d-con"), "note", "x", based_on=[u_con])
    d_unv = _set_claim(instance, s_d, "note", "x", based_on=[u_unv])

    # Retire u_ret.
    _w(instance, {"op": "retire", "target": u_ret, "reason": "was-rescinded"})
    # Contest u_con by adding a contending value in the same single-valued slot.
    _set_claim(instance, s_con, "note", "contender B", contend=True)
    # Revise u_unv (we will simulate missing historical proof below).
    _revise_claim_meaning_preserving(instance, u_unv)

    # Retired upstream: always refused, even with allow_value_changed=True.
    out_ret = _repin(instance, targets=(d_ret,), allow_value_changed=True)
    assert out_ret.refused
    assert out_ret.refusal is not None
    assert out_ret.refusal.code == "cruxible.repin.retired_or_unverified"
    assert out_ret.blocked[0].classification == "retired_or_unverified"

    # Contested upstream: always refused, even with allow_value_changed=True.
    out_con = _repin(instance, targets=(d_con,), allow_value_changed=True)
    assert out_con.refused
    assert out_con.refusal is not None
    assert out_con.refusal.code == "cruxible.repin.retired_or_unverified"
    assert out_con.blocked[0].edges[0].reason == "upstream_contested"

    # Missing historical proof: always refused, even with allow_value_changed=True.
    monkeypatch.setattr(
        "cruxible_core.service.authoring.repin._historical_claim",
        lambda *_a, **_kw: None,
    )
    out_unv = _repin(instance, targets=(d_unv,), allow_value_changed=True)
    assert out_unv.refused
    assert out_unv.refusal is not None
    assert out_unv.refusal.code == "cruxible.repin.retired_or_unverified"
    assert out_unv.blocked[0].edges[0].reason == "historical_proof_missing"


# ---------------------------------------------------------------------------
# Rule 2: Per-Claim all-or-nothing eligibility & based-on-only scope
# ---------------------------------------------------------------------------


def test_rule2_any_blocked_edge_leaves_claim_untouched_including_from_upstream(
    tmp_path: Path,
) -> None:
    instance, _keys = _repin_world(tmp_path)
    u1_sub = _create_item(instance, "u1")
    u2_sub = _create_item(instance, "u2")
    clean_sub = _create_item(instance, "clean")
    mixed_sub = _create_item(instance, "mixed")

    u1 = _set_claim(instance, u1_sub, "status", "active")
    u2 = _set_claim(instance, u2_sub, "status", "draft")
    clean_dep = _set_claim(instance, clean_sub, "note", "clean", based_on=[u1])
    mixed_dep = _set_claim(instance, mixed_sub, "note", "mixed", based_on=[u1, u2])

    u1_new = _revise_claim_meaning_preserving(instance, u1)
    # u2 changes value -> blocked for mechanical repin.
    _set_claim(instance, u2_sub, "status", "closed", because="Close u2.")

    mixed_digest_before = claim_artifact_digest(_read_claim(instance, mixed_dep)).tagged
    # Under --from-upstream u1: clean_dep repins, mixed_dep MUST remain untouched!
    out = _repin(instance, from_upstream=u1)
    assert out.status == "accepted"
    assert [item.claim for item in out.repinned] == [clean_dep]
    assert _based_on_map(instance, clean_dep) == {u1: u1_new}
    assert [item.claim for item in out.blocked] == [mixed_dep]
    assert claim_artifact_digest(_read_claim(instance, mixed_dep)).tagged == mixed_digest_before


def test_rule2_clears_based_on_while_preserving_unobserved_subject_end_on_same_row(
    tmp_path: Path,
) -> None:
    """Repaired based-on edges clear while subject_end_unobserved on the same next row remains."""

    instance = pair_world(tmp_path)
    built = _w(
        instance,
        create("c", COMPONENT, "pkg:maven/log4j-core@2.14.1"),
        create("i", INVENTORY, "web"),
        create("v", VULN, "CVE-2021-44832"),
        create("o", OCCURRENCE, {"inventory": {"created": "i"}, "component": {"created": "c"}}),
        {"op": "set", "subject": {"created": "o"}, "field": "scope", "value": "required"},
        create(
            "a",
            APP_EXPOSURE,
            {"occurrence": {"created": "o"}, "vulnerability": {"created": "v"}},
        ),
    )
    comp = next(
        item.subject
        for item in built.changes
        if item.op == "create" and item.subject and item.subject.startswith(COMPONENT)
    )
    vuln = next(
        item.subject
        for item in built.changes
        if item.op == "create" and item.subject and item.subject.startswith(VULN)
    )
    occ = next(
        item.subject
        for item in built.changes
        if item.op == "create" and item.subject and item.subject.startswith(OCCURRENCE)
    )
    app_exp = next(
        item.subject
        for item in built.changes
        if item.op == "create" and item.subject and item.subject.startswith(APP_EXPOSURE)
    )
    scope_id = next(
        item.claim.removeprefix("Claim:")
        for item in built.changes
        if item.op == "set" and item.field == "scope"
    )
    # Add an observation on component so retiring it makes component an unobserved end of occ.
    end_obs = (
        _w(
            instance,
            {"op": "add", "subject": comp, "field": "affected_by", "value": vuln},
        )
        .changes[0]
        .claim.removeprefix("Claim:")
    )

    # Place judgment on occ with based-on a separate upstream Claim on app_exp!
    up_just = (
        _w(
            instance,
            {
                "op": "set",
                "subject": app_exp,
                "field": "justification",
                "value": "component_not_present",
            },
        )
        .changes[0]
        .claim.removeprefix("Claim:")
    )

    # Revise scope_id on occ to pin up_just via based_on.
    _w(
        instance,
        {
            "op": "set",
            "subject": occ,
            "field": "scope",
            "value": "required",
            "based_on": [up_just],
        },
        because="Pin scope based on app exposure justification.",
    )

    # 1. Retire component's only non-key observation -> subject_end_unobserved on scope_id!
    _w(instance, {"op": "retire", "target": end_obs, "reason": "was-rescinded"})
    # 2. Meaning-preserving revision of up_just -> stale based-on pin on scope_id!
    new_up_digest = _revise_claim_meaning_preserving(instance, up_just)

    def _stale_inputs_for(cid: str) -> list[dict[str, Any]]:
        res = service_playbill_next(
            instance,
            request=NextRequest(
                evaluation_time=datetime.now(UTC),
                access_profile=CoverageAccessProfile(profile_id="owner"),
                full_ids=True,
            ),
        )
        rows = [
            item
            for item in res.items
            if item.reason == "claim_dependency_stale" and item.subject_identity == f"Claim:{cid}"
        ]
        assert len(rows) == 1
        return list(rows[0].detail["stale_inputs"])

    before_inputs = _stale_inputs_for(scope_id)
    assert any(entry.get("pin_role") == BASED_ON_CLAIM_PIN_ROLE for entry in before_inputs)
    assert any(
        "cruxible.impact.subject_end_unobserved" in entry.get("impact_reasons", ())
        for entry in before_inputs
    )

    # Repin clears ONLY the based-on edge; subject_end_unobserved MUST remain on the same row!
    out = _repin(instance, all_stale=True)
    assert out.status == "accepted"
    assert [item.claim for item in out.repinned] == [scope_id]
    assert _based_on_map(instance, scope_id) == {up_just: new_up_digest}

    after_inputs = _stale_inputs_for(scope_id)
    assert not any(entry.get("pin_role") == BASED_ON_CLAIM_PIN_ROLE for entry in after_inputs)
    assert any(
        "cruxible.impact.subject_end_unobserved" in entry.get("impact_reasons", ())
        for entry in after_inputs
    )


# ---------------------------------------------------------------------------
# Rule 3: Preserve complete backing, check own evidence, attestations, governance
# ---------------------------------------------------------------------------


def test_rule3_preserves_complete_statement_backing_citations_and_no_reobservations(
    tmp_path: Path,
) -> None:
    instance, _keys = _repin_world(tmp_path)
    up_sub = _create_item(instance, "up")
    keep_sub = _create_item(instance, "keep")
    down_sub = _create_item(instance, "down")

    up_id = _set_claim(instance, up_sub, "status", "active")
    keep_id = _set_claim(instance, keep_sub, "status", "draft")
    down_id = _set_claim(
        instance,
        down_sub,
        "shell_field",
        "exact preserved value",
        based_on=[up_id, keep_id],
    )
    before = _read_claim(instance, down_id)
    keep_digest = claim_artifact_digest(_read_claim(instance, keep_id)).tagged

    new_up_digest = _revise_claim_meaning_preserving(instance, up_id)

    out = _repin(instance, targets=(down_id,))
    assert out.status == "accepted"

    after = _read_claim(instance, down_id)
    # Complete statement, backing, citations, source_mappings, referent_context preserved!
    assert after.statement == before.statement
    assert after.backing == before.backing
    assert after.backing.citations == before.backing.citations
    assert after.backing.capture_digests == before.backing.capture_digests
    assert after.backing.source_mappings == before.backing.source_mappings
    assert after.backing.referent_context == before.backing.referent_context
    # Non-based-on pins identical; non-stale based-on pin kept; stale based-on pin updated.
    before_non_based = [p for p in before.pins if p.role != BASED_ON_CLAIM_PIN_ROLE]
    after_non_based = [p for p in after.pins if p.role != BASED_ON_CLAIM_PIN_ROLE]
    assert after_non_based == before_non_based
    assert _based_on_map(instance, down_id) == {up_id: new_up_digest, keep_id: keep_digest}
    # Zero re-observations manufactured.
    assert ReobservationReader.of(instance).sequence(down_id) == 0


def test_rule3_blocks_stale_evidence_and_snapshot_drift_and_version_bound_attestation_loss(
    tmp_path: Path,
) -> None:
    instance, keys = _repin_world(tmp_path)
    up_sub = _create_item(instance, "up")
    stale_sub = _create_item(instance, "stale-claim")
    snap_sub = _create_item(instance, "snap-claim")
    att_parent_sub = _create_item(instance, "att-parent")
    att_child_sub = _create_item(instance, "att-child")

    up_id = _set_claim(instance, up_sub, "status", "active")

    # 1. Claim whose own evidence expires (stale_after = 1s; we backdate its capture/observed_at).
    stale_id = _set_claim(instance, stale_sub, "fresh_field", "aged", based_on=[up_id])

    # 2. Claim backed by a governed snapshot that subsequently drifts.
    snap_bytes_v1 = b"alpha: 100\nbeta: 200\n"
    snap_body_v1 = instance.body_store().store(snap_bytes_v1)
    _commit_authoring(
        instance,
        ChangeSetAuthoringPayload(
            members=(
                SourceAuthoringPayload(
                    source_id="snap-doc",
                    media_type="text/plain",
                    spec=SnapshotSourceSpec(
                        body_digest=snap_body_v1.digest,
                        byte_length=snap_body_v1.byte_length,
                        label="doc.txt",
                    ),
                ),
            ),
            rationale="Register snapshot v1.",
        ),
    )
    snap_id = _set_claim(
        instance,
        snap_sub,
        "snapshot_field",
        "100",
        based_on=[up_id],
        evidence=SnapshotEvidence(source_id="snap-doc", anchor="alpha: 100"),
    )
    # Replace snapshot body so snap_id's anchor drifts!
    snap_bytes_v2 = b"alpha: 999\nbeta: 200\n"
    snap_body_v2 = instance.body_store().store(snap_bytes_v2)
    prev_snap = parse_source(
        head_tree(instance)[source_path("snap-doc")], path=source_path("snap-doc")
    )
    _commit_authoring(
        instance,
        ChangeSetAuthoringPayload(
            members=(
                SourceAuthoringPayload(
                    source_id="snap-doc",
                    media_type="text/plain",
                    spec=SnapshotSourceSpec(
                        body_digest=snap_body_v2.digest,
                        byte_length=snap_body_v2.byte_length,
                        label="doc.txt",
                    ),
                    replace=True,
                    predecessor_digest=source_digest(prev_snap).tagged,
                ),
            ),
            rationale="Update snapshot v2 so anchor drifts.",
        ),
    )

    # 3. Claim requiring 2 supporting control domains: 1 self Capture + 1 version-bound
    # accepted ClaimAttestation. Current revision is supported, BUT an authored successor
    # loses the version-bound attestation and would become uncovered!
    # Also attach a healthy grandchild resting on att_parent to prove att_parent is NOT
    # allowed to serve as an intermediate in the chain!
    att_parent_id = _set_claim(instance, att_parent_sub, "two_domain", "attested", based_on=[up_id])
    owner_key = keys["owner"]
    assert owner_key is not None
    signed_att = _sign_claim_attestation(
        instance, owner_key, att_parent_id, tmp_path, stance="support"
    )
    _commit_authoring(instance, AttestationAuthoringPayload(attestation=signed_att))

    att_child_id = _set_claim(
        instance, att_child_sub, "note", "grandchild", based_on=[att_parent_id]
    )

    # Wait past stale_id's 1s freshness horizon, then do meaning-preserving revision of up_id.
    import time

    time.sleep(1.1)
    _revise_claim_meaning_preserving(instance, up_id)

    out = _repin(instance, all_stale=True)
    assert out.status == "unchanged"
    assert out.repinned == ()
    blocked = {item.claim: item for item in out.blocked}
    assert blocked[stale_id].reason == "claim_evidence_stale"
    assert blocked[snap_id].reason == "citation_drifted"
    assert blocked[att_parent_id].reason == "successor_loses_support"
    assert blocked[att_child_id].reason == "upstream_blocked"
    assert att_parent_id in blocked[att_child_id].blocked_by_claims


def test_rule3_blocks_contradicting_door_attestation(tmp_path: Path) -> None:
    instance, keys = _repin_world(tmp_path)
    up_sub = _create_item(instance, "up")
    down_sub = _create_item(instance, "down")
    up_id = _set_claim(instance, up_sub, "status", "active")
    down_id = _set_claim(instance, down_sub, "note", "challenged", based_on=[up_id])

    # Append a contradicting examined_existing door attestation on down_id.
    owner_key = keys["owner"]
    assert owner_key is not None
    signed = _sign_claim_attestation(instance, owner_key, down_id, tmp_path, stance="contradict")
    service_append_claim_attestation(
        instance,
        request=ClaimAttestationAppendRequest(attestation=signed),
        actor_id="owner",
    )

    _revise_claim_meaning_preserving(instance, up_id)

    out = _repin(instance, targets=(down_id,))
    assert out.refused
    assert out.refusal is not None
    assert out.refusal.code == "cruxible.repin.contradicting_evidence"


def test_rule3_cosign_independent_reviewer_approval_and_replan_if_inputs_move(
    tmp_path: Path,
) -> None:
    instance, keys = _repin_world(tmp_path, cosign=True)
    reviewer_key = keys["reviewer"]
    assert reviewer_key is not None
    reviewer_signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=reviewer_key.private_key_path,
        expected_public_key=reviewer_key.principal.public_key,
        forbidden_roots=(tmp_path / "workspace", instance.root),
    )

    def _approve_and_activate(proposal_id: str, *, reviewed_digest: str | None = None) -> Any:
        challenge = service_prepare_playbill_approval(
            instance,
            proposal_id=proposal_id,
            signer_id="reviewer",
            access=BodyAccessContext(principal_id="reviewer"),
            reviewed_candidate_digest=reviewed_digest,
        )
        approval = reviewer_signer.sign(challenge.statement)
        return service_submit_playbill_approval(
            instance,
            proposal_id=challenge.proposal_id,
            attestation=approval,
            authenticated_submitter="reviewer",
            activate_when_complete=True,
            may_activate=True,
            reviewed_candidate_digest=reviewed_digest,
        )

    def _cosigned_write(*changes: dict[str, Any], because: str = "Cosigned write.") -> Any:
        out = service_playbill_write(
            instance,
            request=WriteRequest(changes=tuple(changes), because=because, full_ids=True),  # type: ignore[arg-type]
            caller=ADMIN_CALLER,
        )
        assert out.status == "awaiting_approval"
        assert out.proposal is not None
        receipt = _approve_and_activate(out.proposal.proposal_id)
        assert getattr(receipt, "activation", None) is not None, receipt
        assert receipt.activation.status == "accepted", receipt
        return out

    up_sub = _cosigned_write(create("u", ITEM, "up")).changes[0].subject
    down_sub = _cosigned_write(create("d", ITEM, "down")).changes[0].subject
    assert up_sub is not None and down_sub is not None
    up_id = (
        _cosigned_write({"op": "set", "subject": up_sub, "field": "status", "value": "active"})
        .changes[0]
        .claim
    )
    assert up_id is not None
    down_id = (
        _cosigned_write(
            {"op": "set", "subject": down_sub, "field": "note", "value": "dep", "based_on": [up_id]}
        )
        .changes[0]
        .claim
    )
    assert down_id is not None

    # Meaning-preserving revision of up_id under cosign.
    old_up = _read_claim(instance, up_id)
    coord = AuthoringIntentCoordinator.for_instance(instance)
    body1 = b"Fresh review backing v2."
    view = coord.create(
        actor=OWNER,
        payload=ChangeSetAuthoringPayload(
            members=(
                ClaimAuthoringPayload(
                    statement=AuthoringClaimStatement(
                        subject=old_up.statement.subject,
                        predicate=old_up.statement.predicate,
                        qualifier=old_up.statement.qualifier,
                        object=old_up.statement.object,
                        role=old_up.statement.role,
                    ),
                    rationale="Re-assert v2.",
                    source=SelfSourceBody(content_base64=base64.b64encode(body1).decode("ascii")),
                    revises=up_id,
                    replaces_citations=tuple(
                        c.citation_id
                        for c in old_up.backing.citations
                        if c.origin == "self_source" and c.role == "copy"
                    ),
                ),
            ),
            rationale="Re-assert v2.",
        ),
        canonical_timestamp=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    )
    sub = coord.submit(view.intent.intent_id, actor=OWNER)
    assert sub.status.proposal_id is not None
    _approve_and_activate(sub.status.proposal_id)

    # 1. Repin submits for independent reviewer approval.
    pending = _repin(instance, all_stale=True)
    assert pending.status == "awaiting_approval"
    assert pending.proposal is not None
    assert pending.approval is not None
    assert "reviewer" in pending.approval.eligible_approvers

    # 2. Move the upstream input BEFORE activation -> activating old proposal MUST fail stale!
    _cosigned_write(
        {"op": "set", "subject": up_sub, "field": "status", "value": "closed"},
        because="Move upstream before repin activates.",
    )
    with pytest.raises(ProposalStale):
        _approve_and_activate(pending.proposal.proposal_id)

    # 3. Replan cleanly after upstream changed value: requires explicit allow_value_changed!
    replan_blocked = _repin(instance, all_stale=True)
    assert replan_blocked.status == "unchanged"
    assert replan_blocked.blocked[0].classification == "value_changed"

    replan_explicit = _repin(instance, targets=(down_id,), allow_value_changed=True)
    assert replan_explicit.status == "awaiting_approval", (
        replan_explicit.refusal,
        replan_explicit.blocked,
    )
    assert replan_explicit.proposal is not None
    final_receipt = _approve_and_activate(
        replan_explicit.proposal.proposal_id,
    )
    assert getattr(final_receipt, "activation", None) is not None, final_receipt
    assert final_receipt.activation.status == "accepted"
    assert _based_on_map(instance, down_id) == {
        up_id: claim_artifact_digest(_read_claim(instance, up_id)).tagged
    }


# ---------------------------------------------------------------------------
# Rule 4: Reverse-pin closure, diamonds, cycles, and 500-change bound
# ---------------------------------------------------------------------------


def test_rule4_atomic_closure_clean_diamond_and_idempotent_retry(tmp_path: Path) -> None:
    """Diamond A -> B -> C and A -> D -> C deduplicates C and settles atomically in one gen."""

    instance, _keys = _repin_world(tmp_path)
    sa = _create_item(instance, "a")
    sb = _create_item(instance, "b")
    sd = _create_item(instance, "d")
    sc = _create_item(instance, "c")

    a_id = _set_claim(instance, sa, "status", "active")
    b_id = _set_claim(instance, sb, "note", "branch B", based_on=[a_id])
    d_id = _set_claim(instance, sd, "note", "branch D", based_on=[a_id])
    c_id = _set_claim(instance, sc, "note", "join C", based_on=[b_id, d_id])

    a_new_digest = _revise_claim_meaning_preserving(instance, a_id)
    gen_before = instance.generation_for_semantic_root(
        instance.accepted_coordinate().semantic_root
    ).sequence

    out = _repin(instance, all_stale=True)
    assert out.status == "accepted"
    # Exactly one new generation for the entire diamond closure!
    assert (
        instance.generation_for_semantic_root(instance.accepted_coordinate().semantic_root).sequence
        == gen_before + 1
    )
    # Deduplicated: C appears exactly once, after BOTH B and D in topological order.
    assert len(out.closure) == 3
    assert set(out.closure) == {b_id, d_id, c_id}
    assert out.closure.index(b_id) < out.closure.index(c_id)
    assert out.closure.index(d_id) < out.closure.index(c_id)
    assert out.repinned[-1].claim == c_id
    assert out.repinned[-1].propagated is True

    # Verify all pins point to the brand-new accepted digests!
    b_new = claim_artifact_digest(_read_claim(instance, b_id)).tagged
    d_new = claim_artifact_digest(_read_claim(instance, d_id)).tagged
    assert _based_on_map(instance, b_id) == {a_id: a_new_digest}
    assert _based_on_map(instance, d_id) == {a_id: a_new_digest}
    assert _based_on_map(instance, c_id) == {b_id: b_new, d_id: d_new}

    # Zero stale dependency rows left in next!
    nxt = service_playbill_next(
        instance,
        request=NextRequest(
            evaluation_time=datetime.now(UTC),
            access_profile=CoverageAccessProfile(profile_id="owner"),
            full_ids=True,
        ),
    )
    assert [i for i in nxt.items if i.reason == "claim_dependency_stale"] == []

    # Retry after acceptance yields zero writes.
    head_after = instance.accepted_coordinate().git_oid
    retry = _repin(instance, all_stale=True)
    assert retry.status == "unchanged"
    assert retry.repinned == ()
    assert retry.blocked == ()
    assert instance.accepted_coordinate().git_oid == head_after


def test_rule4_diamond_with_one_blocked_branch_and_retry_zero_writes(tmp_path: Path) -> None:
    """In diamond A->B->C, A->D->C where D is blocked by E, B repins while D & C stay untouched."""

    instance, _keys = _repin_world(tmp_path)
    sa = _create_item(instance, "a")
    se = _create_item(instance, "e")
    sb = _create_item(instance, "b")
    sd = _create_item(instance, "d")
    sc = _create_item(instance, "c")

    a_id = _set_claim(instance, sa, "status", "active")
    e_id = _set_claim(instance, se, "status", "draft")
    b_id = _set_claim(instance, sb, "note", "clean branch", based_on=[a_id])
    d_id = _set_claim(instance, sd, "note", "blocked branch", based_on=[a_id, e_id])
    c_id = _set_claim(instance, sc, "note", "diamond join", based_on=[b_id, d_id])

    a_new = _revise_claim_meaning_preserving(instance, a_id)
    # E changes value -> blocks branch D and therefore blocks join C.
    _set_claim(instance, se, "status", "closed", because="Change E value.")

    d_before = claim_artifact_digest(_read_claim(instance, d_id)).tagged
    c_before = claim_artifact_digest(_read_claim(instance, c_id)).tagged

    out = _repin(instance, all_stale=True)
    assert out.status == "accepted"
    assert [item.claim for item in out.repinned] == [b_id]
    assert out.closure == (b_id,)
    assert _based_on_map(instance, b_id) == {a_id: a_new}

    # D and C remain completely untouched and clearly reported in blocked.
    assert claim_artifact_digest(_read_claim(instance, d_id)).tagged == d_before
    assert claim_artifact_digest(_read_claim(instance, c_id)).tagged == c_before
    blocked = {item.claim: item for item in out.blocked}
    assert set(blocked) == {d_id, c_id}
    assert blocked[d_id].reason == "value_changed"
    assert blocked[c_id].reason == "upstream_blocked"
    assert blocked[c_id].blocked_by_claims == (d_id,)

    # Retry after acceptance yields ZERO writes!
    head_after = instance.accepted_coordinate().git_oid
    retry = _repin(instance, all_stale=True)
    assert retry.status == "unchanged"
    assert retry.repinned == ()
    assert {item.claim for item in retry.blocked} == {d_id, c_id}
    assert instance.accepted_coordinate().git_oid == head_after


def test_rule4_explicitly_refuses_based_on_cycle(tmp_path: Path) -> None:
    """A 3-generation cycle (A_v1 <- B_v1 <- A_v2) is explicitly refused with based_on_cycle."""

    instance, _keys = _repin_world(tmp_path)
    sa = _create_item(instance, "cyc-a")
    sb = _create_item(instance, "cyc-b")

    # Gen 1: A_v1 (no based_on)
    a_id = _set_claim(instance, sa, "note", "node A")
    # Gen 2: B_v1 based_on A_v1
    b_id = _set_claim(instance, sb, "note", "node B", based_on=[a_id])
    # Gen 3: A_v2 based_on B_v1 (valid across generations, leaves B_v1 stale on A_v1!)
    _set_claim(instance, sa, "note", "node A", based_on=[b_id], because="Create cross-gen cycle.")

    head_before = instance.accepted_coordinate().git_oid
    out = _repin(instance, all_stale=True)
    assert out.refused
    assert out.refusal is not None
    assert out.refusal.code == "cruxible.repin.based_on_cycle"
    assert instance.accepted_coordinate().git_oid == head_before


def test_rule4_explicitly_refuses_batch_exceeding_500_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repin closure exceeding MAX_REPIN_CHANGES is explicitly refused."""

    instance, _keys = _repin_world(tmp_path)
    up_sub = _create_item(instance, "hub")
    up_id = _set_claim(instance, up_sub, "status", "active")

    # Use monkeypatch on MAX_REPIN_CHANGES to keep the unit test fast while proving
    # exact enforcement of the atomic batch bound (and check real constant == 500).
    from cruxible_client.contracts.repin import MAX_REPIN_CHANGES

    assert MAX_REPIN_CHANGES == 500
    for idx in range(4):
        sub = _create_item(instance, f"leaf-{idx}")
        _set_claim(instance, sub, "note", f"v-{idx}", based_on=[up_id])

    _revise_claim_meaning_preserving(instance, up_id)

    monkeypatch.setattr("cruxible_core.service.authoring.repin.MAX_REPIN_CHANGES", 3)
    head_before = instance.accepted_coordinate().git_oid
    out = _repin(instance, all_stale=True)
    assert out.refused
    assert out.refusal is not None
    assert out.refusal.code == "cruxible.repin.batch_limit_exceeded"
    assert instance.accepted_coordinate().git_oid == head_before


def test_rule1_ordered_enum_reordering_and_rule3_at_moved_refusal(tmp_path: Path) -> None:
    """Ordered enum rank shift routes to value_changed; --at fails if inputs moved."""

    from cruxible_client.contracts.claim_types import claim_type_digest
    from cruxible_client.contracts.shapes import EnumType

    instance, _keys = _repin_world(tmp_path)
    up_sub = _create_item(instance, "lvl-up")
    down_sub = _create_item(instance, "lvl-down")
    up_id = _set_claim(instance, up_sub, "level", "medium")
    down_id = _set_claim(instance, down_sub, "note", "uses level", based_on=[up_id])

    # Snapshot coordinate before upstream moves.
    earlier_oid = instance.accepted_coordinate().git_oid[:12]

    # Reorder ordered_enum from [low, medium, high] to [low, high, medium]:
    # "medium" keeps the exact same literal string, but its relative rank changed!
    old_ct = parse_claim_type(
        head_tree(instance)[claim_type_path(LEVEL)], path=claim_type_path(LEVEL)
    )
    new_ct = old_ct.model_copy(
        update={
            "value": EnumType(members=("low", "high", "medium"), ordered=True),
            "lifecycle": old_ct.lifecycle.model_copy(
                update={"predecessor_digest": claim_type_digest(old_ct).tagged}
            ),
        }
    )
    _commit_authoring(
        instance,
        ChangeSetAuthoringPayload(
            members=(
                ClaimTypeSuccessionMember(
                    successor=new_ct,
                    dependents=(
                        ClaimTypeSuccessionDependent(
                            identity=_read_claim(instance, up_id).identity,
                            disposition="successor",
                        ),
                    ),
                ),
            ),
            rationale="Reorder ordered enum members.",
        ),
    )

    # Bulk all_stale MUST classify as value_changed (enum_member_order_changed)!
    bulk = _repin(instance, all_stale=True)
    assert bulk.status == "unchanged"
    assert bulk.repinned == ()
    assert len(bulk.blocked) == 1
    assert bulk.blocked[0].classification == "value_changed"
    assert bulk.blocked[0].edges[0].reason == "enum_member_order_changed"

    # Explicit repin pinned to earlier_oid BEFORE upstream moved MUST refuse inputs_moved!
    stale_at = _repin(
        instance,
        targets=(down_id,),
        allow_value_changed=True,
        at=earlier_oid,
    )
    assert stale_at.refused
    assert stale_at.refusal is not None
    assert stale_at.refusal.code == "cruxible.repin.inputs_moved"

    # Explicit repin at current head with allow_value_changed=True succeeds!
    ok = _repin(instance, targets=(down_id,), allow_value_changed=True)
    assert ok.status == "accepted"
    assert [item.claim for item in ok.repinned] == [down_id]


def test_rule1_ordered_enum_insertion_and_removal_before_selected_member(
    tmp_path: Path,
) -> None:
    """Inserting or removing a member before the selected member shifts rank to value_changed."""

    from cruxible_client.contracts.claim_types import claim_type_digest
    from cruxible_client.contracts.shapes import EnumType

    instance, _keys = _repin_world(tmp_path)
    up_sub = _create_item(instance, "lvl-rank-up")
    down_sub = _create_item(instance, "lvl-rank-down")
    up_id = _set_claim(instance, up_sub, "level", "medium")
    down_id = _set_claim(instance, down_sub, "note", "uses medium rank", based_on=[up_id])

    def _succeed_level(members: tuple[str, ...], rationale: str) -> None:
        old_ct = parse_claim_type(
            head_tree(instance)[claim_type_path(LEVEL)], path=claim_type_path(LEVEL)
        )
        new_ct = old_ct.model_copy(
            update={
                "value": EnumType(members=members, ordered=True),
                "lifecycle": old_ct.lifecycle.model_copy(
                    update={"predecessor_digest": claim_type_digest(old_ct).tagged}
                ),
            }
        )
        _commit_authoring(
            instance,
            ChangeSetAuthoringPayload(
                members=(
                    ClaimTypeSuccessionMember(
                        successor=new_ct,
                        dependents=(
                            ClaimTypeSuccessionDependent(
                                identity=_read_claim(instance, up_id).identity,
                                disposition="successor",
                            ),
                        ),
                    ),
                ),
                rationale=rationale,
            ),
        )

    # 1. Insert a member ahead of "medium": rank changes from 1 -> 2.
    _succeed_level(("minimal", "low", "medium", "high"), "Insert minimal ahead of low.")
    bulk_insert = _repin(instance, all_stale=True)
    assert bulk_insert.status == "unchanged"
    assert bulk_insert.repinned == ()
    assert len(bulk_insert.blocked) == 1
    assert bulk_insert.blocked[0].claim == down_id
    assert bulk_insert.blocked[0].classification == "value_changed"
    assert bulk_insert.blocked[0].edges[0].reason == "enum_member_order_changed"

    # Explicitly repin with allow_value_changed=True so we can test removal next.
    accepted_insert = _repin(instance, targets=(down_id,), allow_value_changed=True)
    assert accepted_insert.status == "accepted"

    # 2. Remove a member ahead of "medium": rank changes from 2 -> 1.
    _succeed_level(("low", "medium", "high"), "Remove minimal ahead of low.")
    bulk_remove = _repin(instance, all_stale=True)
    assert bulk_remove.status == "unchanged"
    assert bulk_remove.repinned == ()
    assert len(bulk_remove.blocked) == 1
    assert bulk_remove.blocked[0].claim == down_id
    assert bulk_remove.blocked[0].classification == "value_changed"
    assert bulk_remove.blocked[0].edges[0].reason == "enum_member_order_changed"

    accepted_remove = _repin(instance, targets=(down_id,), allow_value_changed=True)
    assert accepted_remove.status == "accepted"

    # 3. Appending a member AFTER "medium" preserves rank (still index 1, same predecessors).
    _succeed_level(("low", "medium", "high", "critical"), "Append critical after high.")
    bulk_append = _repin(instance, all_stale=True)
    assert bulk_append.status == "accepted"
    assert [item.claim for item in bulk_append.repinned] == [down_id]
    assert bulk_append.repinned[0].repinned_edges[0].classification == "value_unchanged"


def test_rule3_blocks_parent_supported_only_by_version_bound_claim_reobservation(
    tmp_path: Path,
) -> None:
    """Successor evaluation must not reuse predecessor version-bound Claim reobservations."""

    from cruxible_client.contracts.claims import LiteralClaimObject
    from cruxible_client.contracts.semantic import SemanticAddress
    from cruxible_client.contracts.temporal import utc_now
    from cruxible_core.service.evidence.evidence import service_evaluate_playbill_claim_verdict

    instance, _keys = _repin_world(tmp_path)
    reobs_pred = f"{ITEM}.reobs_fresh"
    reobs_ct = identity_claim_type(
        "reobs_fresh",
        value_type={"type": "string"},
        canonical_form=None,
        predicate=reobs_pred,
        subject_kinds=(ITEM,),
    ).model_copy(
        update={
            "evidence_freshness": ClaimEvidenceFreshness(
                stale_after=ClaimFreshnessDuration(microseconds=60_000_000),
            )
        }
    )
    _commit_authoring(
        instance,
        lower_authoring_input(
            ChangeSetInput(
                kind="change_set",
                rationale="Add 60s freshness ClaimType for version-bound reobservation test.",
                members=(ClaimTypeInput(kind="claim_type", claim_type=reobs_ct),),
            )
        ),
    )

    up_sub = _create_item(instance, "reobs-up")
    parent_sub = _create_item(instance, "reobs-parent")
    child_sub = _create_item(instance, "reobs-child")

    up_id = _set_claim(instance, up_sub, "status", "active")

    # Author parent_id with a backdated timestamp (120s ago > 60s stale_after) so its
    # original backing Capture is stale now.
    old_ts = (utc_now() - timedelta(seconds=120)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    parent_subject = SemanticAddress.whole_artifact(f"subjects/{parent_sub}.json")
    parent_body = SelfSourceBody(content_base64=base64.b64encode(b"parent backing").decode("ascii"))
    parent_payload = ClaimAuthoringPayload(
        statement=AuthoringClaimStatement(
            subject=parent_subject,
            predicate=reobs_pred,
            object=LiteralClaimObject(value="fresh-via-reobs"),
            role="observation",
        ),
        rationale="Initial aged observation.",
        source=parent_body,
        based_on=(up_id,),
    )
    coord = AuthoringIntentCoordinator.for_instance(instance)
    view = coord.create(actor=OWNER, payload=parent_payload, canonical_timestamp=old_ts)
    submitted = coord.submit(view.intent.intent_id, actor=OWNER)
    assert submitted.status.proposal_id is not None
    receipt = service_activate_playbill_proposal(
        instance,
        proposal_id=submitted.status.proposal_id,
        activated_by=OWNER.actor_id,
    )
    assert getattr(receipt, "status", None) == "accepted"
    parent_id = view.intent.semantic_identity

    # Confirm parent_id is currently stale before re-observation.
    before_verdict = service_evaluate_playbill_claim_verdict(
        instance,
        claim_identity=f"Claim:{parent_id}",
        evaluation_time=utc_now(),
    ).verdict
    assert before_verdict.verdict == "stale_evidence"
    assert before_verdict.currency == "stale"

    # Restate parent_id with identical content right now: lowers to content_already_cited
    # and records a version-bound per-Claim reobservation record in ClaimReobservationStore.
    reobs_ts = utc_now().strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    reobs_payload = parent_payload.model_copy(
        update={
            "revises": parent_id,
            "rationale": "Re-observe identical content.",
        }
    )
    reobs_view = coord.create(actor=OWNER, payload=reobs_payload, canonical_timestamp=reobs_ts)
    reobs_submitted = coord.submit(reobs_view.intent.intent_id, actor=OWNER)
    assert reobs_submitted.status.state == "accepted"
    assert reobs_submitted.status.proposal_id is None
    assert ReobservationReader.of(instance).sequence(parent_id) > 0

    # Confirm parent_id is now supported & current solely because of the version-bound record.
    after_reobs_verdict = service_evaluate_playbill_claim_verdict(
        instance,
        claim_identity=f"Claim:{parent_id}",
        evaluation_time=utc_now(),
    ).verdict
    assert after_reobs_verdict.verdict == "supported"
    assert after_reobs_verdict.currency == "current"

    # Attach a healthy child resting on parent_id, then do a meaning-preserving revision of up_id.
    child_id = _set_claim(instance, child_sub, "note", "depends on parent", based_on=[parent_id])
    _revise_claim_meaning_preserving(instance, up_id)

    # Bulk repin MUST block parent_id (successor loses version-bound reobservation freshness)
    # and MUST block child_id (upstream_blocked), staging nothing!
    bulk = _repin(instance, all_stale=True)
    assert bulk.status == "unchanged"
    assert bulk.repinned == ()
    blocked = {item.claim: item for item in bulk.blocked}
    assert blocked[parent_id].reason == "successor_loses_support"
    assert blocked[child_id].reason == "upstream_blocked"
    assert parent_id in blocked[child_id].blocked_by_claims

    # Explicit target repin on parent_id MUST also refuse with successor_loses_support.
    explicit = _repin(instance, targets=(parent_id,))
    assert explicit.refused
    assert explicit.refusal is not None
    assert explicit.refusal.code == "cruxible.repin.successor_loses_support"


def test_generic_authoring_refuses_crafted_inherited_backing_payloads(tmp_path: Path) -> None:
    """Direct generic authoring cannot bypass repin bindings, target equality, or safety rules."""

    from cruxible_client.contracts.authoring.models import (
        InheritedBackingPin,
        InheritedBackingSource,
    )
    from cruxible_client.contracts.claims import LiteralClaimObject
    from cruxible_client.contracts.temporal import utc_now

    instance, keys = _repin_world(tmp_path)
    owner_key = keys["owner"]
    assert owner_key is not None

    s_u1 = _create_item(instance, "craft-u1")
    s_u2 = _create_item(instance, "craft-u2")
    s_extra = _create_item(instance, "craft-extra")
    s_retired = _create_item(instance, "craft-retired")
    s_contested = _create_item(instance, "craft-contested")
    s_valchg = _create_item(instance, "craft-valchg")
    s_child = _create_item(instance, "craft-child")
    s_child_ret = _create_item(instance, "craft-child-ret")
    s_child_cont = _create_item(instance, "craft-child-cont")
    s_child_val = _create_item(instance, "craft-child-val")

    u1 = _set_claim(instance, s_u1, "status", "active")
    u2 = _set_claim(instance, s_u2, "status", "active")
    u_extra = _set_claim(instance, s_extra, "status", "active")
    u_ret = _set_claim(instance, s_retired, "status", "active")
    u_cont = _set_claim(instance, s_contested, "status", "active")
    u_val = _set_claim(instance, s_valchg, "status", "draft")

    child_pair = _set_claim(instance, s_child, "note", "two-pins", based_on=[u1, u2])
    child_ret = _set_claim(instance, s_child_ret, "note", "on-retired", based_on=[u_ret])
    child_cont = _set_claim(instance, s_child_cont, "note", "on-contested", based_on=[u_cont])
    child_val = _set_claim(instance, s_child_val, "note", "on-valchg", based_on=[u_val])

    # Move u1 (meaning-preserving), retire u_ret, contradict u_cont via door, change u_val value.
    _revise_claim_meaning_preserving(instance, u1)
    _w(instance, {"op": "retire", "target": u_ret, "reason": "was-rescinded"})
    signed_contradict = _sign_claim_attestation(
        instance, owner_key, u_cont, tmp_path, stance="contradict"
    )
    service_append_claim_attestation(
        instance,
        request=ClaimAttestationAppendRequest(attestation=signed_contradict),
        actor_id="owner",
    )
    _set_claim(instance, s_valchg, "status", "closed")

    coord = AuthoringIntentCoordinator.for_instance(instance)

    def _preflight_crafted(
        target_id: str,
        *,
        predecessor_digest: str,
        pins: tuple[InheritedBackingPin, ...],
    ) -> list[str]:
        claim = _read_claim(instance, target_id)
        based_on = tuple(sorted((p.claim_id for p in pins), key=lambda item: item.encode("ascii")))
        sorted_pins = tuple(sorted(pins, key=lambda item: item.claim_id.encode("ascii")))
        payload = ClaimAuthoringPayload(
            statement=AuthoringClaimStatement(
                subject=claim.statement.subject,
                predicate=claim.statement.predicate,
                qualifier=claim.statement.qualifier,
                object=claim.statement.object,
                role=claim.statement.role,
                effective_from=claim.statement.effective_from,
                effective_until=claim.statement.effective_until,
            ),
            rationale="Crafted generic authoring repin attempt.",
            source=InheritedBackingSource(
                expected_predecessor_digest=predecessor_digest,
                expected_upstream_pins=sorted_pins,
            ),
            revises=target_id,
            based_on=based_on,
        )
        ts = utc_now().strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        _intent, computed = coord.preview(actor=OWNER, payload=payload, canonical_timestamp=ts)
        if computed.result.verdict == "passed":
            return []
        return [d.code for d in computed.result.frontier.diagnostics]

    pair_claim = _read_claim(instance, child_pair)
    pair_digest = claim_artifact_digest(pair_claim).tagged
    u1_digest = claim_artifact_digest(_read_claim(instance, u1)).tagged
    u2_digest = claim_artifact_digest(_read_claim(instance, u2)).tagged
    u_extra_digest = claim_artifact_digest(_read_claim(instance, u_extra)).tagged

    # 1. Wrong predecessor digest -> refused.
    codes = _preflight_crafted(
        child_pair,
        predecessor_digest="sha256:" + "9" * 64,
        pins=(
            InheritedBackingPin(claim_id=u1, artifact_digest=u1_digest),
            InheritedBackingPin(claim_id=u2, artifact_digest=u2_digest),
        ),
    )
    assert "cruxible.authoring.repin_inputs_moved" in codes

    # 2. Wrong upstream digest -> refused.
    codes = _preflight_crafted(
        child_pair,
        predecessor_digest=pair_digest,
        pins=(
            InheritedBackingPin(claim_id=u1, artifact_digest="sha256:" + "8" * 64),
            InheritedBackingPin(claim_id=u2, artifact_digest=u2_digest),
        ),
    )
    assert "cruxible.authoring.repin_inputs_moved" in codes

    # 3. Dropped target (only u1 instead of {u1, u2}) -> refused.
    codes = _preflight_crafted(
        child_pair,
        predecessor_digest=pair_digest,
        pins=(InheritedBackingPin(claim_id=u1, artifact_digest=u1_digest),),
    )
    assert "cruxible.authoring.repin_targets_changed" in codes

    # 4. Swapped target ({u1, u_extra} instead of {u1, u2}) -> refused.
    codes = _preflight_crafted(
        child_pair,
        predecessor_digest=pair_digest,
        pins=(
            InheritedBackingPin(claim_id=u1, artifact_digest=u1_digest),
            InheritedBackingPin(claim_id=u_extra, artifact_digest=u_extra_digest),
        ),
    )
    assert "cruxible.authoring.repin_targets_changed" in codes

    # 5. Added target ({u1, u2, u_extra}) -> refused.
    codes = _preflight_crafted(
        child_pair,
        predecessor_digest=pair_digest,
        pins=(
            InheritedBackingPin(claim_id=u1, artifact_digest=u1_digest),
            InheritedBackingPin(claim_id=u2, artifact_digest=u2_digest),
            InheritedBackingPin(claim_id=u_extra, artifact_digest=u_extra_digest),
        ),
    )
    assert "cruxible.authoring.repin_targets_changed" in codes

    # 6. Retired upstream -> refused.
    ret_claim = _read_claim(instance, child_ret)
    u_ret_digest = claim_artifact_digest(_read_claim(instance, u_ret)).tagged
    codes = _preflight_crafted(
        child_ret,
        predecessor_digest=claim_artifact_digest(ret_claim).tagged,
        pins=(InheritedBackingPin(claim_id=u_ret, artifact_digest=u_ret_digest),),
    )
    assert codes and any(
        c in {"cruxible.authoring.based_on_retired", "cruxible.repin.retired_or_unverified"}
        for c in codes
    )

    # 7. Contradicted/blocked upstream -> refused even though upstream is still live.
    cont_claim = _read_claim(instance, child_cont)
    u_cont_digest = claim_artifact_digest(_read_claim(instance, u_cont)).tagged
    codes = _preflight_crafted(
        child_cont,
        predecessor_digest=claim_artifact_digest(cont_claim).tagged,
        pins=(InheritedBackingPin(claim_id=u_cont, artifact_digest=u_cont_digest),),
    )
    assert "cruxible.repin.retired_or_unverified" in codes

    # 8. Unclassified semantic/value change on upstream -> refused.
    val_claim = _read_claim(instance, child_val)
    u_val_digest = claim_artifact_digest(_read_claim(instance, u_val)).tagged
    codes = _preflight_crafted(
        child_val,
        predecessor_digest=claim_artifact_digest(val_claim).tagged,
        pins=(
            InheritedBackingPin(
                claim_id=u_val,
                artifact_digest=u_val_digest,
                classification="value_unchanged",
            ),
        ),
    )
    assert "cruxible.repin.value_changed" in codes

    # 9. Valid meaning-preserving InheritedBackingSource with exact bindings passes.
    assert (
        _preflight_crafted(
            child_pair,
            predecessor_digest=pair_digest,
            pins=(
                InheritedBackingPin(claim_id=u1, artifact_digest=u1_digest),
                InheritedBackingPin(claim_id=u2, artifact_digest=u2_digest),
            ),
        )
        == []
    )
    assert isinstance(pair_claim.statement.object, LiteralClaimObject)

    # 10. Mixed changeset revising upstream outside citation-only rebind / inherited repin
    # (preserving statement while changing its based-on pins so the Claim blob rewrites) beside an
    # InheritedBackingSource child pinning that staged upstream MUST be refused.
    u1_head = _read_claim(instance, u1)
    rev_body = b"Unaccepted mixed-changeset upstream revision."
    rev_u1 = ClaimAuthoringPayload(
        statement=AuthoringClaimStatement(
            subject=u1_head.statement.subject,
            predicate=u1_head.statement.predicate,
            qualifier=u1_head.statement.qualifier,
            object=u1_head.statement.object,
            role=u1_head.statement.role,
        ),
        rationale="Mixed changeset non-inherited revision of upstream.",
        source=SelfSourceBody(content_base64=base64.b64encode(rev_body).decode("ascii")),
        revises=u1,
        based_on=(u2,),
    )
    # Preview the standalone upstream revision first to obtain its exact staged digest.
    ts_mixed = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    _pi, pre_u1 = coord.preview(
        actor=OWNER,
        payload=ChangeSetAuthoringPayload(members=(rev_u1,), rationale="Get staged digest."),
        canonical_timestamp=ts_mixed,
    )
    assert pre_u1.lowered is not None
    staged_u1_bytes = pre_u1.lowered.proposed_tree[claim_path(u1)]
    staged_u1_digest = claim_artifact_digest(
        parse_claim(staged_u1_bytes, path=claim_path(u1))
    ).tagged
    mixed_pins = tuple(
        sorted(
            (
                InheritedBackingPin(claim_id=u1, artifact_digest=staged_u1_digest),
                InheritedBackingPin(claim_id=u2, artifact_digest=u2_digest),
            ),
            key=lambda item: item.claim_id.encode("ascii"),
        )
    )
    child_pinning_staged = ClaimAuthoringPayload(
        statement=AuthoringClaimStatement(
            subject=pair_claim.statement.subject,
            predicate=pair_claim.statement.predicate,
            qualifier=pair_claim.statement.qualifier,
            object=pair_claim.statement.object,
            role=pair_claim.statement.role,
        ),
        rationale="Attempt to pin non-inherited staged upstream in mixed changeset.",
        source=InheritedBackingSource(
            expected_predecessor_digest=pair_digest,
            expected_upstream_pins=mixed_pins,
        ),
        revises=child_pair,
        based_on=tuple(pin.claim_id for pin in mixed_pins),
    )
    from cruxible_client.contracts.authoring.models import authoring_member_identity

    mixed_members = tuple(
        sorted(
            (rev_u1, child_pinning_staged),
            key=lambda m: authoring_member_identity(m).encode("utf-8"),
        )
    )
    _pi2, mixed_res = coord.preview(
        actor=OWNER,
        payload=ChangeSetAuthoringPayload(
            members=mixed_members,
            rationale="Mixed upstream revision + inherited child repin.",
        ),
        canonical_timestamp=ts_mixed,
    )
    mixed_codes = [d.code for d in mixed_res.result.frontier.diagnostics]
    assert "cruxible.repin.retired_or_unverified" in mixed_codes


def test_finding6_repin_work_scales_with_affected_not_unrelated_population(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review finding #6: targeted and bulk repin work stays O(affected) across 10x growth."""

    from cruxible_core.evidence.claim_attestation_store import ClaimAttestationEvidenceStore
    from cruxible_core.indexes.typed_state import TypedStateReader
    from tests.test_consumers.test_next_queue import _drain

    def _measure(label: str, unrelated_count: int) -> dict[str, int]:
        case_dir = tmp_path / label
        case_dir.mkdir()
        instance, keys = _repin_world(case_dir)
        owner_key = keys["owner"]
        assert owner_key is not None
        # One stale target pair to repin.
        u_subj = _create_item(instance, "target-up")
        d_subj = _create_item(instance, "target-down")
        u_id = _set_claim(instance, u_subj, "status", "active")
        d_id = _set_claim(instance, d_subj, "note", "depends-on-target", based_on=[u_id])
        _revise_claim_meaning_preserving(instance, u_id, because="Fresh target upstream")

        # N unrelated healthy based-on pairs + N unrelated door attestations + N unrelated findings.
        for idx in range(unrelated_count):
            uu = _create_item(instance, f"unrelated-up-{idx}")
            ud = _create_item(instance, f"unrelated-down-{idx}")
            uu_id = _set_claim(instance, uu, "status", "active")
            _set_claim(instance, ud, "note", f"healthy-{idx}", based_on=[uu_id])
            # Unrelated door attestation on uu_id (never touches u_id or d_id).
            signed = _sign_claim_attestation(instance, owner_key, uu_id, case_dir, stance="support")
            service_append_claim_attestation(
                instance,
                request=ClaimAttestationAppendRequest(attestation=signed),
                actor_id="owner",
            )
            # Unrelated contested slot creating unrelated next findings.
            uc = _create_item(instance, f"unrelated-conflict-{idx}")
            _set_claim(instance, uc, "status", "active")
            _set_claim(instance, uc, "status", "closed", contend=True)

        # Warm the door frontier cache before measuring steady-state repin work.
        instance.claim_attestation_evidence_store().fold_events_for_claim(f"Claim:{u_id}")

        # Verify stale_based_on_pins contains strictly the 1 stale edge (O(stale), not O(all pins)).
        with instance.bind_accepted_projection(instance.accepted_coordinate()) as proj:
            stale_rows = proj.typed.connection.execute(
                "SELECT COUNT(*) FROM stale_based_on_pins"
            ).fetchone()[0]
            assert stale_rows == 1

        event_pair_reads = 0
        orig_event_pair = ClaimAttestationEvidenceStore._event_pair

        def _counting_event_pair(self: Any, digest: str) -> Any:
            nonlocal event_pair_reads
            event_pair_reads += 1
            return orig_event_pair(self, digest)

        att_rows_returned = 0
        orig_claim_att = TypedStateReader.claim_attestations

        def _counting_claim_att(self: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal att_rows_returned
            rows = orig_claim_att(self, *args, **kwargs)
            att_rows_returned += len(rows)
            return rows

        from cruxible_core.consumers.next import facts as next_facts

        monkeypatch.setattr(ClaimAttestationEvidenceStore, "_event_pair", _counting_event_pair)
        monkeypatch.setattr(TypedStateReader, "claim_attestations", _counting_claim_att)
        monkeypatch.setattr(
            next_facts,
            "served_claim_rows",
            lambda *_a, **_kw: pytest.fail("bulk repin must not scan full served_claim_rows"),
        )

        # 1. Targeted repin preview.
        targeted = _repin(instance, targets=(d_id,), dry_run=True)
        assert targeted.status == "would_accept"
        assert targeted.summary.repinned == 1
        targeted_events = event_pair_reads
        targeted_atts = att_rows_returned

        # 2. Cold-next bulk repin preview (seeds from stale_based_on_pins, not full pins join).
        event_pair_reads = 0
        att_rows_returned = 0
        bulk_cold = _repin(instance, all_stale=True, dry_run=True)
        assert bulk_cold.status == "would_accept"
        assert bulk_cold.summary.repinned == 1
        bulk_cold_events = event_pair_reads
        bulk_cold_atts = att_rows_returned

        # 3. Warm-next bulk repin preview (seeds from family='dependency' only).
        _drain(instance, datetime.now(UTC))
        event_pair_reads = 0
        att_rows_returned = 0
        bulk_warm = _repin(instance, all_stale=True, dry_run=True)
        assert bulk_warm.status == "would_accept"
        assert bulk_warm.summary.repinned == 1
        bulk_warm_events = event_pair_reads
        bulk_warm_atts = att_rows_returned

        # 4. Contradicting new_capture door event on the TARGET Claim exercises _DoorFold
        # and must read ONLY that Claim's law locations, never unrelated Claim-law history.
        from cruxible_core.indexes.history.history_index import HistoryReader

        signed_contradict = _sign_claim_attestation(
            instance, owner_key, d_id, case_dir, stance="contradict"
        )
        service_append_claim_attestation(
            instance,
            request=ClaimAttestationAppendRequest(attestation=signed_contradict),
            actor_id="owner",
        )
        law_locations_returned = 0
        orig_law_locations = HistoryReader.claim_law_locations

        def _counting_law_locations(self: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal law_locations_returned
            rows = orig_law_locations(self, *args, **kwargs)
            law_locations_returned += len(rows)
            return rows

        monkeypatch.setattr(HistoryReader, "claim_law_locations", _counting_law_locations)
        event_pair_reads = 0
        att_rows_returned = 0
        contradicted = _repin(instance, targets=(d_id,), dry_run=True)
        assert contradicted.refused
        assert contradicted.refusal is not None
        assert contradicted.refusal.code == "cruxible.repin.contradicting_evidence"
        return {
            "targeted_events": targeted_events,
            "targeted_atts": targeted_atts,
            "bulk_cold_events": bulk_cold_events,
            "bulk_cold_atts": bulk_cold_atts,
            "bulk_warm_events": bulk_warm_events,
            "bulk_warm_atts": bulk_warm_atts,
            "contradicted_events": event_pair_reads,
            "contradicted_atts": att_rows_returned,
            "contradicted_law_locations": law_locations_returned,
        }

    small = _measure("scale-small", 2)
    large = _measure("scale-large", 20)
    assert small == large
    assert small["targeted_events"] == 0
    assert small["targeted_atts"] == 0
    assert small["bulk_cold_events"] == 0
    assert small["bulk_cold_atts"] == 0
    assert small["bulk_warm_events"] == 0
    assert small["bulk_warm_atts"] == 0
    assert small["contradicted_law_locations"] > 0
    assert small["contradicted_law_locations"] == large["contradicted_law_locations"]


def _make_cosign_helpers(
    instance: Any, keys: dict[str, Any], tmp_path: Path
) -> tuple[Any, Any, Any]:
    reviewer_key = keys["reviewer"]
    assert reviewer_key is not None
    reviewer_signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=reviewer_key.private_key_path,
        expected_public_key=reviewer_key.principal.public_key,
        forbidden_roots=(tmp_path / "workspace", instance.root),
    )

    def _approve(proposal_id: str, *, activate: bool = True) -> Any:
        challenge = service_prepare_playbill_approval(
            instance,
            proposal_id=proposal_id,
            signer_id="reviewer",
            access=BodyAccessContext(principal_id="reviewer"),
        )
        approval = reviewer_signer.sign(challenge.statement)
        return service_submit_playbill_approval(
            instance,
            proposal_id=challenge.proposal_id,
            attestation=approval,
            authenticated_submitter="reviewer",
            activate_when_complete=activate,
            may_activate=True,
        )

    def _cosigned_write(*changes: dict[str, Any], because: str = "Cosigned write.") -> Any:
        out = service_playbill_write(
            instance,
            request=WriteRequest(changes=tuple(changes), because=because, full_ids=True),  # type: ignore[arg-type]
            caller=ADMIN_CALLER,
        )
        assert out.status == "awaiting_approval", out
        assert out.proposal is not None
        receipt = _approve(out.proposal.proposal_id, activate=True)
        assert getattr(receipt, "activation", None) is not None, receipt
        assert receipt.activation.status == "accepted", receipt
        return out

    def _cosigned_meaning_preserving_revise(claim_id: str, body: bytes) -> None:
        old_claim = _read_claim(instance, claim_id)
        coord = AuthoringIntentCoordinator.for_instance(instance)
        view = coord.create(
            actor=OWNER,
            payload=ChangeSetAuthoringPayload(
                members=(
                    ClaimAuthoringPayload(
                        statement=AuthoringClaimStatement(
                            subject=old_claim.statement.subject,
                            predicate=old_claim.statement.predicate,
                            qualifier=old_claim.statement.qualifier,
                            object=old_claim.statement.object,
                            role=old_claim.statement.role,
                        ),
                        rationale="Meaning-preserving re-assertion.",
                        source=SelfSourceBody(
                            content_base64=base64.b64encode(body).decode("ascii")
                        ),
                        revises=claim_id,
                        replaces_citations=tuple(
                            c.citation_id
                            for c in old_claim.backing.citations
                            if c.origin == "self_source" and c.role == "copy"
                        ),
                    ),
                ),
                rationale="Meaning-preserving re-assertion.",
            ),
            canonical_timestamp=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        )
        sub = coord.submit(view.intent.intent_id, actor=OWNER)
        assert sub.status.proposal_id is not None
        receipt = _approve(sub.status.proposal_id, activate=True)
        assert getattr(receipt, "activation", None) is not None
        assert receipt.activation.status == "accepted"

    return _approve, _cosigned_write, _cosigned_meaning_preserving_revise


def test_finding4_same_head_contradicting_door_attestation_blocks_approval_and_activation(
    tmp_path: Path,
) -> None:
    """Finding #4: door contradiction on same head invalidates pending repin at settlement."""

    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal

    # Case A: contradicting door attestation on the repinned Claim itself.
    dir_a = tmp_path / "case_a"
    dir_a.mkdir()
    inst_a, keys_a = _repin_world(dir_a, cosign=True)
    approve_a, write_a, revise_a = _make_cosign_helpers(inst_a, keys_a, dir_a)

    up_sub = write_a(create("u", ITEM, "up")).changes[0].subject
    down_sub = write_a(create("d", ITEM, "down")).changes[0].subject
    assert up_sub is not None and down_sub is not None
    up_id = (
        write_a({"op": "set", "subject": up_sub, "field": "status", "value": "active"})
        .changes[0]
        .claim
    )
    assert up_id is not None
    down_id = (
        write_a(
            {"op": "set", "subject": down_sub, "field": "note", "value": "dep", "based_on": [up_id]}
        )
        .changes[0]
        .claim
    )
    assert down_id is not None

    revise_a(up_id, b"Meaning-preserving upstream refresh v2.")

    pending_1 = _repin(inst_a, targets=(down_id,))
    assert pending_1.status == "awaiting_approval" and pending_1.proposal is not None
    pending_2 = _repin(inst_a, targets=(down_id,))
    assert pending_2.status == "awaiting_approval" and pending_2.proposal is not None

    # Pre-approve pending_2 BEFORE the contradiction arrives (held for later activation).
    held = approve_a(pending_2.proposal.proposal_id, activate=False)
    assert held.not_activated == "held"
    head_before = inst_a.accepted_coordinate().git_oid

    # Now append a contradicting door attestation on down_id (Git head DOES NOT MOVE!).
    signed_down = _sign_claim_attestation(
        inst_a, keys_a["owner"], down_id, dir_a, stance="contradict"
    )
    service_append_claim_attestation(
        inst_a,
        request=ClaimAttestationAppendRequest(attestation=signed_down),
        actor_id="owner",
    )
    assert inst_a.accepted_coordinate().git_oid == head_before

    # Approving pending_1 on the same head must refuse immediately with ProposalStale.
    with pytest.raises(ProposalStale) as approve_exc:
        approve_a(pending_1.proposal.proposal_id, activate=True)
    assert approve_exc.value.reason == "cruxible.repin.contradicting_evidence"
    assert inst_a.accepted_coordinate().git_oid == head_before

    # Activating the already-approved pending_2 on the same head must refuse under settlement guard.
    with pytest.raises(ProposalStale) as activate_exc:
        service_activate_playbill_proposal(
            inst_a,
            proposal_id=pending_2.proposal.proposal_id,
            activated_by="reviewer",
        )
    assert activate_exc.value.reason == "cruxible.repin.contradicting_evidence"
    assert inst_a.accepted_coordinate().git_oid == head_before

    # Case B: contradicting door attestation on the UPSTREAM Claim on the same Git head.
    dir_b = tmp_path / "case_b"
    dir_b.mkdir()
    inst_b, keys_b = _repin_world(dir_b, cosign=True)
    approve_b, write_b, revise_b = _make_cosign_helpers(inst_b, keys_b, dir_b)

    up_sub_b = write_b(create("ub", ITEM, "up")).changes[0].subject
    down_sub_b = write_b(create("db", ITEM, "down")).changes[0].subject
    assert up_sub_b is not None and down_sub_b is not None
    up_id_b = (
        write_b({"op": "set", "subject": up_sub_b, "field": "status", "value": "active"})
        .changes[0]
        .claim
    )
    assert up_id_b is not None
    down_id_b = (
        write_b(
            {
                "op": "set",
                "subject": down_sub_b,
                "field": "note",
                "value": "dep",
                "based_on": [up_id_b],
            }
        )
        .changes[0]
        .claim
    )
    assert down_id_b is not None

    revise_b(up_id_b, b"Upstream refresh v2.")
    pending_b = _repin(inst_b, targets=(down_id_b,))
    assert pending_b.status == "awaiting_approval" and pending_b.proposal is not None

    held_b = approve_b(pending_b.proposal.proposal_id, activate=False)
    assert held_b.not_activated == "held"
    head_before_b = inst_b.accepted_coordinate().git_oid

    # Contradict upstream Claim via door attestation without moving Git head.
    signed_up = _sign_claim_attestation(
        inst_b, keys_b["owner"], up_id_b, dir_b, stance="contradict"
    )
    service_append_claim_attestation(
        inst_b,
        request=ClaimAttestationAppendRequest(attestation=signed_up),
        actor_id="owner",
    )
    assert inst_b.accepted_coordinate().git_oid == head_before_b

    with pytest.raises(ProposalStale) as activate_b_exc:
        service_activate_playbill_proposal(
            inst_b,
            proposal_id=pending_b.proposal.proposal_id,
            activated_by="reviewer",
        )
    assert activate_b_exc.value.reason == "cruxible.repin.retired_or_unverified"
    assert inst_b.accepted_coordinate().git_oid == head_before_b


def test_finding4_same_head_freshness_expiry_blocks_approval_and_activation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #4: freshness deadline passing on same Git head invalidates pending repin."""

    from cruxible_core.service.authoring import repin as repin_mod
    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal

    # Case A: repinned Claim's own freshness deadline expires while pending on same head.
    dir_a = tmp_path / "exp_own"
    dir_a.mkdir()
    inst_a, keys_a = _repin_world(dir_a, cosign=True)
    approve_a, write_a, revise_a = _make_cosign_helpers(inst_a, keys_a, dir_a)

    # Define a 60-second freshness ClaimType under cosign.
    exp_note_ct = identity_claim_type(
        "expiring_note",
        value_type={"type": "string"},
        canonical_form=None,
        predicate=f"{ITEM}.expiring_note",
        subject_kinds=(ITEM,),
    ).model_copy(
        update={
            "evidence_freshness": ClaimEvidenceFreshness(
                stale_after=ClaimFreshnessDuration(microseconds=60_000_000),
            )
        }
    )
    coord = AuthoringIntentCoordinator.for_instance(inst_a)
    ct_view = coord.create(
        actor=OWNER,
        payload=lower_authoring_input(
            ChangeSetInput(
                kind="change_set",
                rationale="Add 60s freshness ClaimType.",
                members=(ClaimTypeInput(kind="claim_type", claim_type=exp_note_ct),),
            )
        ),
        canonical_timestamp=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    )
    ct_sub = coord.submit(ct_view.intent.intent_id, actor=OWNER)
    assert ct_sub.status.proposal_id is not None
    assert approve_a(ct_sub.status.proposal_id, activate=True).activation.status == "accepted"

    up_sub = write_a(create("u", ITEM, "up")).changes[0].subject
    down_sub = write_a(create("d", ITEM, "down")).changes[0].subject
    assert up_sub is not None and down_sub is not None
    up_id = (
        write_a({"op": "set", "subject": up_sub, "field": "status", "value": "active"})
        .changes[0]
        .claim
    )
    assert up_id is not None
    down_id = (
        write_a(
            {
                "op": "set",
                "subject": down_sub,
                "field": "expiring_note",
                "value": "fresh-now",
                "based_on": [up_id],
            }
        )
        .changes[0]
        .claim
    )
    assert down_id is not None

    revise_a(up_id, b"Meaning-preserving upstream refresh v2.")

    pending_1 = _repin(inst_a, targets=(down_id,))
    assert pending_1.status == "awaiting_approval" and pending_1.proposal is not None
    pending_2 = _repin(inst_a, targets=(down_id,))
    assert pending_2.status == "awaiting_approval" and pending_2.proposal is not None
    assert approve_a(pending_2.proposal.proposal_id, activate=False).not_activated == "held"
    head_before = inst_a.accepted_coordinate().git_oid

    # Advance repin clock past 60s stale_after WITHOUT moving Git head.
    expired_time = datetime.now(UTC) + timedelta(seconds=120)
    monkeypatch.setattr(repin_mod, "utc_now", lambda: expired_time)

    with pytest.raises(ProposalStale) as approve_exc:
        approve_a(pending_1.proposal.proposal_id, activate=True)
    assert approve_exc.value.reason == "cruxible.repin.claim_evidence_stale"
    assert inst_a.accepted_coordinate().git_oid == head_before

    with pytest.raises(ProposalStale) as activate_exc:
        service_activate_playbill_proposal(
            inst_a,
            proposal_id=pending_2.proposal.proposal_id,
            activated_by="reviewer",
        )
    assert activate_exc.value.reason == "cruxible.repin.claim_evidence_stale"
    assert inst_a.accepted_coordinate().git_oid == head_before

    # Case B: UPSTREAM Claim's freshness deadline expires while pending on same head.
    monkeypatch.undo()
    dir_b = tmp_path / "exp_up"
    dir_b.mkdir()
    inst_b, keys_b = _repin_world(dir_b, cosign=True)
    approve_b, write_b, revise_b = _make_cosign_helpers(inst_b, keys_b, dir_b)

    exp_status_ct = identity_claim_type(
        "expiring_status",
        value_type={"type": "string"},
        canonical_form=None,
        predicate=f"{ITEM}.expiring_status",
        subject_kinds=(ITEM,),
    ).model_copy(
        update={
            "evidence_freshness": ClaimEvidenceFreshness(
                stale_after=ClaimFreshnessDuration(microseconds=60_000_000),
            )
        }
    )
    coord_b = AuthoringIntentCoordinator.for_instance(inst_b)
    ct_view_b = coord_b.create(
        actor=OWNER,
        payload=lower_authoring_input(
            ChangeSetInput(
                kind="change_set",
                rationale="Add 60s freshness upstream ClaimType.",
                members=(ClaimTypeInput(kind="claim_type", claim_type=exp_status_ct),),
            )
        ),
        canonical_timestamp=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    )
    ct_sub_b = coord_b.submit(ct_view_b.intent.intent_id, actor=OWNER)
    assert ct_sub_b.status.proposal_id is not None
    assert approve_b(ct_sub_b.status.proposal_id, activate=True).activation.status == "accepted"

    up_sub_b = write_b(create("ub", ITEM, "up")).changes[0].subject
    down_sub_b = write_b(create("db", ITEM, "down")).changes[0].subject
    assert up_sub_b is not None and down_sub_b is not None
    up_id_b = (
        write_b({"op": "set", "subject": up_sub_b, "field": "expiring_status", "value": "active"})
        .changes[0]
        .claim
    )
    assert up_id_b is not None
    down_id_b = (
        write_b(
            {
                "op": "set",
                "subject": down_sub_b,
                "field": "note",
                "value": "dep",
                "based_on": [up_id_b],
            }
        )
        .changes[0]
        .claim
    )
    assert down_id_b is not None

    revise_b(up_id_b, b"Fresh upstream v2.")
    pending_b = _repin(inst_b, targets=(down_id_b,))
    assert pending_b.status == "awaiting_approval" and pending_b.proposal is not None
    assert approve_b(pending_b.proposal.proposal_id, activate=False).not_activated == "held"
    head_before_b = inst_b.accepted_coordinate().git_oid

    monkeypatch.setattr(repin_mod, "utc_now", lambda: datetime.now(UTC) + timedelta(seconds=120))
    with pytest.raises(ProposalStale) as activate_b_exc:
        service_activate_playbill_proposal(
            inst_b,
            proposal_id=pending_b.proposal.proposal_id,
            activated_by="reviewer",
        )
    assert activate_b_exc.value.reason == "cruxible.repin.retired_or_unverified"
    assert inst_b.accepted_coordinate().git_oid == head_before_b


def test_finding4_unrelated_moved_head_still_enforces_operational_evidence_recheck(
    tmp_path: Path,
) -> None:
    """Finding #4: unrelated head move cannot land exact bytes past a door contradiction."""

    inst, keys = _repin_world(tmp_path, cosign=True)
    approve, write, revise = _make_cosign_helpers(inst, keys, tmp_path)

    up_sub = write(create("u", ITEM, "up")).changes[0].subject
    down_sub = write(create("d", ITEM, "down")).changes[0].subject
    assert up_sub is not None and down_sub is not None
    up_id = (
        write({"op": "set", "subject": up_sub, "field": "status", "value": "active"})
        .changes[0]
        .claim
    )
    assert up_id is not None
    down_id = (
        write(
            {"op": "set", "subject": down_sub, "field": "note", "value": "dep", "based_on": [up_id]}
        )
        .changes[0]
        .claim
    )
    assert down_id is not None

    revise(up_id, b"Meaning-preserving upstream refresh v2.")
    pending = _repin(inst, targets=(down_id,))
    assert pending.status == "awaiting_approval" and pending.proposal is not None

    # Move Git head with an unrelated Subject and append a contradicting door attestation.
    write(create("unrelated", ITEM, "unrelated"))
    signed = _sign_claim_attestation(inst, keys["owner"], down_id, tmp_path, stance="contradict")
    service_append_claim_attestation(
        inst,
        request=ClaimAttestationAppendRequest(attestation=signed),
        actor_id="owner",
    )
    head_before = inst.accepted_coordinate().git_oid

    with pytest.raises(ProposalStale):
        approve(pending.proposal.proposal_id, activate=True)
    assert inst.accepted_coordinate().git_oid == head_before


def test_finding4_attestation_append_is_serialized_with_repin_settlement_cas(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Residual #4a: attestation append cannot race between repin check and MAIN_CAS."""

    import threading
    from contextlib import contextmanager

    from cruxible_core.evidence.claim_attestation_store import ClaimAttestationEvidenceStore
    from cruxible_core.ledger.activation import ActivationPublisher
    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal

    # Part A: let a concurrent service_append_claim_attestation finish all pre-lock
    # verification (resolve_accepted_coordinate, verify_attestation_referent, duplicate,
    # verify_attestation_admission) and pause right at ClaimAttestationEvidenceStore.append
    # entry. Then start settlement and pause it AFTER commit_guard enters serialization_lock
    # and BEFORE MAIN_CAS. Release the append thread and prove it reaches _hold_lock and
    # blocks specifically on the shared attestation store lock until MAIN_CAS finishes.
    dir_a = tmp_path / "race_a"
    dir_a.mkdir()
    inst_a, keys_a = _repin_world(dir_a, cosign=True)
    approve_a, write_a, revise_a = _make_cosign_helpers(inst_a, keys_a, dir_a)

    up_sub_a = write_a(create("ua", ITEM, "up")).changes[0].subject
    down_sub_a = write_a(create("da", ITEM, "down")).changes[0].subject
    assert up_sub_a is not None and down_sub_a is not None
    up_id_a = (
        write_a({"op": "set", "subject": up_sub_a, "field": "status", "value": "active"})
        .changes[0]
        .claim
    )
    assert up_id_a is not None
    down_id_a = (
        write_a(
            {
                "op": "set",
                "subject": down_sub_a,
                "field": "note",
                "value": "dep",
                "based_on": [up_id_a],
            }
        )
        .changes[0]
        .claim
    )
    assert down_id_a is not None

    revise_a(up_id_a, b"Meaning-preserving upstream refresh v2.")
    pending_a = _repin(inst_a, targets=(down_id_a,))
    assert pending_a.status == "awaiting_approval" and pending_a.proposal is not None
    held_a = approve_a(pending_a.proposal.proposal_id, activate=False)
    assert held_a.not_activated == "held"

    signed_a = _sign_claim_attestation(
        inst_a, keys_a["owner"], down_id_a, dir_a, stance="contradict"
    )
    append_ready_to_write = threading.Event()
    release_append_write = threading.Event()
    entered_publish = threading.Event()
    release_publish = threading.Event()
    append_entering_lock = threading.Event()
    append_acquired_lock = threading.Event()
    append_done = threading.Event()
    order: list[str] = []
    order_lock = threading.Lock()
    orig_activate_locked = ActivationPublisher._activate_locked
    orig_store_append = ClaimAttestationEvidenceStore.append
    orig_hold_lock = ClaimAttestationEvidenceStore._hold_lock
    append_thread_ref: list[threading.Thread] = []

    def _paused_store_append(self: Any, *args: Any, **kwargs: Any) -> Any:
        if append_thread_ref and threading.current_thread() is append_thread_ref[0]:
            append_ready_to_write.set()
            assert release_append_write.wait(timeout=10.0)
        return orig_store_append(self, *args, **kwargs)

    def _paused_activate_locked(self: Any, *args: Any, **kwargs: Any) -> Any:
        with order_lock:
            order.append("publish_entered")
        entered_publish.set()
        assert release_publish.wait(timeout=10.0)
        result = orig_activate_locked(self, *args, **kwargs)
        with order_lock:
            order.append("publish_done")
        return result

    @contextmanager
    def _instrumented_hold_lock(self: Any) -> Any:
        # Only track _hold_lock after append_ready_to_write is set (i.e. inside
        # store.append itself, not the earlier pre-verification duplicate() read).
        is_store_append_lock = bool(
            append_thread_ref
            and threading.current_thread() is append_thread_ref[0]
            and append_ready_to_write.is_set()
        )
        if is_store_append_lock:
            with order_lock:
                order.append("append_entering_lock")
            append_entering_lock.set()
        with orig_hold_lock(self):
            if is_store_append_lock:
                with order_lock:
                    order.append("append_acquired_lock")
                append_acquired_lock.set()
            yield

    monkeypatch.setattr(ClaimAttestationEvidenceStore, "append", _paused_store_append)
    monkeypatch.setattr(ActivationPublisher, "_activate_locked", _paused_activate_locked)
    monkeypatch.setattr(ClaimAttestationEvidenceStore, "_hold_lock", _instrumented_hold_lock)

    activate_out: dict[str, Any] = {}
    append_out: dict[str, Any] = {}

    def _run_activate() -> None:
        try:
            activate_out["result"] = service_activate_playbill_proposal(
                inst_a,
                proposal_id=pending_a.proposal.proposal_id,
                activated_by="reviewer",
            )
        except BaseException as exc:
            activate_out["error"] = exc

    def _run_append() -> None:
        try:
            append_out["result"] = service_append_claim_attestation(
                inst_a,
                request=ClaimAttestationAppendRequest(attestation=signed_a),
                actor_id="owner",
            )
            with order_lock:
                order.append("append_done")
        except BaseException as exc:
            append_out["error"] = exc
        finally:
            append_done.set()

    # Capture lock_path before t_activate acquires instance._state_lock, since
    # claim_attestation_evidence_store() acquires _state_lock on access.
    store_lock_path_a = inst_a.claim_attestation_evidence_store().lock_path

    # Start append first so it completes all pre-lock verification and pauses at store.append.
    t_append = threading.Thread(target=_run_append)
    append_thread_ref.append(t_append)
    t_append.start()
    try:
        assert append_ready_to_write.wait(timeout=10.0)

        # Now start settlement and pause it inside commit_guard right before MAIN_CAS.
        t_activate = threading.Thread(target=_run_activate)
        t_activate.start()
        try:
            assert entered_publish.wait(timeout=10.0)

            # Release the pre-verified store.append and prove it reaches _hold_lock immediately
            # and stays blocked on the attestation store serialization lock while MAIN_CAS is
            # paused.
            import fcntl
            import os

            release_append_write.set()
            assert append_entering_lock.wait(timeout=5.0)
            # Deterministic nonblocking contention proof on the shared OS flock lock file:
            # t_activate holds LOCK_EX across MAIN_CAS, so a nonblocking probe must fail
            # immediately with BlockingIOError while t_append waits inside _hold_lock.
            probe_fd = os.open(store_lock_path_a, os.O_RDWR)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(probe_fd)
            assert not append_acquired_lock.is_set()
            assert not append_done.is_set()
        finally:
            release_publish.set()
            t_activate.join(timeout=10.0)
    finally:
        release_append_write.set()
        t_append.join(timeout=10.0)
    assert not t_activate.is_alive() and not t_append.is_alive()
    assert "error" not in activate_out, activate_out.get("error")
    assert "error" not in append_out, append_out.get("error")
    assert getattr(activate_out["result"], "status", None) == "accepted"
    assert order == [
        "publish_entered",
        "append_entering_lock",
        "publish_done",
        "append_acquired_lock",
        "append_done",
    ]

    # Part B: when the contradicting append completes before commit_guard enters,
    # settlement refuses before _activate_locked / MAIN_CAS ever runs.
    monkeypatch.undo()
    dir_b = tmp_path / "race_b"
    dir_b.mkdir()
    inst_b, keys_b = _repin_world(dir_b, cosign=True)
    approve_b, write_b, revise_b = _make_cosign_helpers(inst_b, keys_b, dir_b)

    up_sub_b = write_b(create("ub", ITEM, "up")).changes[0].subject
    down_sub_b = write_b(create("db", ITEM, "down")).changes[0].subject
    assert up_sub_b is not None and down_sub_b is not None
    up_id_b = (
        write_b({"op": "set", "subject": up_sub_b, "field": "status", "value": "active"})
        .changes[0]
        .claim
    )
    assert up_id_b is not None
    down_id_b = (
        write_b(
            {
                "op": "set",
                "subject": down_sub_b,
                "field": "note",
                "value": "dep",
                "based_on": [up_id_b],
            }
        )
        .changes[0]
        .claim
    )
    assert down_id_b is not None

    revise_b(up_id_b, b"Meaning-preserving upstream refresh v2.")
    pending_b = _repin(inst_b, targets=(down_id_b,))
    assert pending_b.status == "awaiting_approval" and pending_b.proposal is not None
    assert approve_b(pending_b.proposal.proposal_id, activate=False).not_activated == "held"
    head_before_b = inst_b.accepted_coordinate().git_oid

    cas_called = False
    orig_activate_locked_b = ActivationPublisher._activate_locked

    def _spy_activate_locked(self: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal cas_called
        cas_called = True
        return orig_activate_locked_b(self, *args, **kwargs)

    monkeypatch.setattr(ActivationPublisher, "_activate_locked", _spy_activate_locked)

    signed_b = _sign_claim_attestation(
        inst_b, keys_b["owner"], down_id_b, dir_b, stance="contradict"
    )
    service_append_claim_attestation(
        inst_b,
        request=ClaimAttestationAppendRequest(attestation=signed_b),
        actor_id="owner",
    )
    with pytest.raises(ProposalStale) as stale_b:
        service_activate_playbill_proposal(
            inst_b,
            proposal_id=pending_b.proposal.proposal_id,
            activated_by="reviewer",
        )
    assert stale_b.value.reason == "cruxible.repin.contradicting_evidence"
    assert not cas_called
    assert inst_b.accepted_coordinate().git_oid == head_before_b


def test_finding4_concurrent_approval_and_activation_never_deadlock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #4 P1: approval and activation share one lock order (_state_lock -> attestation)."""

    import threading

    from cruxible_client.contracts.attestations import ApprovalStatement
    from cruxible_core.runtime.instance import PlaybillInstance
    from cruxible_core.service.authoring.documents import (
        service_activate_playbill_proposal,
        service_submit_playbill_approval,
    )
    from cruxible_core.service.evidence.evidence import BodyAccessContext
    from cruxible_core.service.proposals.review import service_prepare_playbill_approval

    inst, keys = _repin_world(tmp_path, cosign=True)
    approve, write, revise = _make_cosign_helpers(inst, keys, tmp_path)

    up1_sub = write(create("u1", ITEM, "up1")).changes[0].subject
    down1_sub = write(create("d1", ITEM, "down1")).changes[0].subject
    up2_sub = write(create("u2", ITEM, "up2")).changes[0].subject
    down2_sub = write(create("d2", ITEM, "down2")).changes[0].subject
    assert up1_sub and down1_sub and up2_sub and down2_sub

    up1 = write({"op": "set", "subject": up1_sub, "field": "status", "value": "active"}).changes[0]
    up2 = write({"op": "set", "subject": up2_sub, "field": "status", "value": "active"}).changes[0]
    assert up1.claim and up2.claim
    down1 = write(
        {
            "op": "set",
            "subject": down1_sub,
            "field": "note",
            "value": "dep1",
            "based_on": [up1.claim],
        }
    ).changes[0]
    down2 = write(
        {
            "op": "set",
            "subject": down2_sub,
            "field": "note",
            "value": "dep2",
            "based_on": [up2.claim],
        }
    ).changes[0]
    assert down1.claim and down2.claim

    revise(up1.claim, b"Meaning-preserving refresh up1 v2.")
    revise(up2.claim, b"Meaning-preserving refresh up2 v2.")
    p1 = _repin(inst, targets=(down1.claim,))
    p2 = _repin(inst, targets=(down2.claim,))
    assert p1.proposal is not None and p2.proposal is not None
    pid1 = p1.proposal.proposal_id
    pid2 = p2.proposal.proposal_id

    # Hold approval on p2 so it is ready to activate; pre-sign p1 for concurrent approval.
    import fcntl
    import os

    from cruxible_client.authoring.signing import LocalEd25519ApprovalSigner

    assert approve(pid2, activate=False).not_activated == "held"
    challenge1 = service_prepare_playbill_approval(
        inst,
        proposal_id=pid1,
        signer_id="reviewer",
        access=BodyAccessContext(principal_id="reviewer"),
    )
    reviewer_signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=keys["reviewer"].private_key_path,
        expected_public_key=keys["reviewer"].principal.public_key,
        forbidden_roots=(inst.root,),
    )
    att1 = reviewer_signer.sign(ApprovalStatement.model_validate(challenge1.statement))

    # Coordinate approval and activation with events and verify lock hierarchy
    # directly: wrap _state_lock to track per-thread hold depth, park approval
    # immediately after claim_attestation_evidence_store() returns (BEFORE it
    # enters serialization_lock()), and start activation concurrently.
    # Under the old inverted order, approval did NOT hold _state_lock when the
    # store getter returned, so activation entered settle_and_activate and
    # acquired _state_lock before approval grabbed serialization_lock -> deadlock.
    from contextlib import contextmanager

    from cruxible_core.evidence.claim_attestation_store import ClaimAttestationEvidenceStore

    # Pre-initialize the cached store before either thread runs.
    store = inst.claim_attestation_evidence_store()
    store_lock_path = store.lock_path

    class _TrackedRLock:
        def __init__(self, inner: threading.RLock) -> None:
            self._inner = inner
            self._meta = threading.Lock()
            self.depth: dict[int, int] = {}

        def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
            ok = (
                self._inner.acquire(blocking=blocking)
                if timeout == -1
                else self._inner.acquire(blocking=blocking, timeout=timeout)
            )
            if ok:
                tid = threading.get_ident()
                with self._meta:
                    self.depth[tid] = self.depth.get(tid, 0) + 1
            return ok

        def release(self) -> None:
            tid = threading.get_ident()
            with self._meta:
                self.depth[tid] = max(0, self.depth.get(tid, 0) - 1)
            self._inner.release()

        def __enter__(self) -> bool:
            return self.acquire()

        def __exit__(self, *args: object) -> None:
            self.release()

    tracked_state_lock = _TrackedRLock(inst._state_lock)
    inst._state_lock = tracked_state_lock  # type: ignore[assignment]

    app_obtained_store = threading.Event()
    release_app_store = threading.Event()
    act_entered_prepare = threading.Event()
    app_thread_ref: list[threading.Thread] = []
    act_thread_ref: list[threading.Thread] = []
    hold_lock_state_depths: dict[str, list[int]] = {"approve": [], "activate": []}
    orig_get_store = PlaybillInstance.claim_attestation_evidence_store
    orig_hold_lock = ClaimAttestationEvidenceStore._hold_lock
    orig_prepare_gen = PlaybillInstance.prepare_generation
    paused_app_once = False

    def _instrumented_get_store(self: Any) -> Any:
        nonlocal paused_app_once
        result = orig_get_store(self)
        if (
            not paused_app_once
            and app_thread_ref
            and threading.current_thread() is app_thread_ref[0]
        ):
            paused_app_once = True
            app_obtained_store.set()
            assert release_app_store.wait(timeout=10.0)
        return result

    @contextmanager
    def _instrumented_hold_lock(self: Any) -> Any:
        tid = threading.get_ident()
        cur_depth = tracked_state_lock.depth.get(tid, 0)
        if app_thread_ref and threading.current_thread() is app_thread_ref[0]:
            hold_lock_state_depths["approve"].append(cur_depth)
        elif act_thread_ref and threading.current_thread() is act_thread_ref[0]:
            hold_lock_state_depths["activate"].append(cur_depth)
        with orig_hold_lock(self):
            yield

    def _spy_prepare_gen(self: Any, *args: Any, **kwargs: Any) -> Any:
        if act_thread_ref and threading.current_thread() is act_thread_ref[0]:
            act_entered_prepare.set()
        return orig_prepare_gen(self, *args, **kwargs)

    monkeypatch.setattr(
        PlaybillInstance, "claim_attestation_evidence_store", _instrumented_get_store
    )
    monkeypatch.setattr(ClaimAttestationEvidenceStore, "_hold_lock", _instrumented_hold_lock)
    monkeypatch.setattr(PlaybillInstance, "prepare_generation", _spy_prepare_gen)

    act_out: dict[str, Any] = {}
    app_out: dict[str, Any] = {}

    def _run_activate() -> None:
        try:
            act_out["result"] = service_activate_playbill_proposal(
                inst, proposal_id=pid2, activated_by="reviewer"
            )
        except BaseException as exc:
            act_out["error"] = exc

    def _run_approve() -> None:
        try:
            app_out["result"] = service_submit_playbill_approval(
                inst,
                proposal_id=pid1,
                attestation=att1,
                authenticated_submitter="reviewer",
                activate_when_complete=False,
                may_activate=True,
            )
        except BaseException as exc:
            app_out["error"] = exc

    t_app = threading.Thread(target=_run_approve)
    t_act = threading.Thread(target=_run_activate)
    app_thread_ref.append(t_app)
    act_thread_ref.append(t_act)
    t_app.start()
    try:
        assert app_obtained_store.wait(timeout=10.0)
        # Immediately after obtaining the store reference (and BEFORE entering
        # serialization_lock()), approval MUST already hold _state_lock (which
        # distinguishes unified order from the old inverted order where approval
        # released _state_lock inside the store getter before locking flock).
        assert t_app.ident is not None
        assert tracked_state_lock.depth.get(t_app.ident, 0) >= 1
        probe_acquired = tracked_state_lock.acquire(blocking=False)
        if probe_acquired:
            tracked_state_lock.release()
        assert not probe_acquired
        # The attestation flock is not yet held while parked before serialization_lock.
        probe_fd = os.open(store_lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(probe_fd, fcntl.LOCK_UN)
        finally:
            os.close(probe_fd)
        # Start concurrent activation while approval is parked holding _state_lock.
        t_act.start()
        assert not act_entered_prepare.wait(timeout=0.05)
    finally:
        release_app_store.set()
        t_app.join(timeout=10.0)
        if t_act.is_alive():
            t_act.join(timeout=10.0)
    assert not t_act.is_alive(), "activation deadlocked"
    assert not t_app.is_alive(), "approval deadlocked"
    assert "error" not in act_out, act_out.get("error")
    assert getattr(act_out["result"], "status", None) == "accepted"
    assert "error" not in app_out, app_out.get("error")
    # Both approval and activation entered the attestation lock strictly while
    # already holding _state_lock (depth >= 1).
    assert hold_lock_state_depths["approve"]
    assert all(d >= 1 for d in hold_lock_state_depths["approve"])
    assert hold_lock_state_depths["activate"]
    assert all(d >= 1 for d in hold_lock_state_depths["activate"])


def test_finding4_missing_origin_intent_fails_closed_on_approval_activation_and_moved_head(
    tmp_path: Path,
) -> None:
    """Residual #4b: unreadable origin intent cannot disable repin settlement guards."""

    import shutil

    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal

    inst, keys = _repin_world(tmp_path, cosign=True)
    approve, write, revise = _make_cosign_helpers(inst, keys, tmp_path)

    up_sub = write(create("u", ITEM, "up")).changes[0].subject
    down_sub = write(create("d", ITEM, "down")).changes[0].subject
    assert up_sub is not None and down_sub is not None
    up_id = (
        write({"op": "set", "subject": up_sub, "field": "status", "value": "active"})
        .changes[0]
        .claim
    )
    assert up_id is not None
    down_id = (
        write(
            {"op": "set", "subject": down_sub, "field": "note", "value": "dep", "based_on": [up_id]}
        )
        .changes[0]
        .claim
    )
    assert down_id is not None

    revise(up_id, b"Meaning-preserving upstream refresh v2.")

    pending_approve = _repin(inst, targets=(down_id,))
    pending_activate = _repin(inst, targets=(down_id,))
    pending_moved = _repin(inst, targets=(down_id,))
    assert (
        pending_approve.proposal is not None
        and pending_activate.proposal is not None
        and pending_moved.proposal is not None
    )
    assert approve(pending_activate.proposal.proposal_id, activate=False).not_activated == "held"

    # Remove retained authoring intents so the origin cannot be established.
    exhaust = inst.root / inst.descriptor.storage.exhaust
    shutil.rmtree(exhaust / "authoring-intents")
    head_before = inst.accepted_coordinate().git_oid

    # 1. Same-head approval must fail closed with input_unavailable (not treat as ordinary).
    with pytest.raises(ProposalStale) as approve_exc:
        approve(pending_approve.proposal.proposal_id, activate=True)
    assert approve_exc.value.reason == "input_unavailable"
    assert inst.accepted_coordinate().git_oid == head_before

    # 2. Same-head activation must fail closed with input_unavailable.
    with pytest.raises(ProposalStale) as activate_exc:
        service_activate_playbill_proposal(
            inst,
            proposal_id=pending_activate.proposal.proposal_id,
            activated_by="reviewer",
        )
    assert activate_exc.value.reason == "input_unavailable"
    assert inst.accepted_coordinate().git_oid == head_before

    # 3. Moved-head review must NOT fall back to _land_exact_bytes_for_review.
    write(create("unrelated", ITEM, "unrelated"))
    head_after_unrelated = inst.accepted_coordinate().git_oid
    assert head_after_unrelated != head_before
    with pytest.raises(ProposalStale) as moved_exc:
        approve(pending_moved.proposal.proposal_id, activate=True)
    assert moved_exc.value.reason == "input_unavailable"
    assert inst.accepted_coordinate().git_oid == head_after_unrelated


def test_w3d_additive_same_statement_evidence_leaves_based_on_pins_fresh(tmp_path: Path) -> None:
    """W3D control: additive same-statement evidence attaches via ClaimEvidenceAttachment
    without rewriting the upstream Claim digest, so downstream based-on pins stay fresh."""
    instance, _keys = _repin_world(tmp_path)
    up_sub = _create_item(instance, "upstream-additive")
    down_sub = _create_item(instance, "down-additive")

    up_id = _set_claim(instance, up_sub, "status", "active")
    down_id = _set_claim(instance, down_sub, "note", "depends on upstream", based_on=[up_id])
    old_up = _read_claim(instance, up_id)
    old_digest = claim_artifact_digest(old_up).tagged

    body = b"Additional corroborating self-source note without citation replacement."
    _commit_authoring(
        instance,
        ChangeSetAuthoringPayload(
            members=(
                ClaimAuthoringPayload(
                    statement=AuthoringClaimStatement(
                        subject=old_up.statement.subject,
                        predicate=old_up.statement.predicate,
                        qualifier=old_up.statement.qualifier,
                        object=old_up.statement.object,
                        role=old_up.statement.role,
                    ),
                    rationale="Attach corroborating evidence without replacing citations.",
                    source=SelfSourceBody(content_base64=base64.b64encode(body).decode("ascii")),
                    revises=old_up.identity.name,
                ),
            ),
            rationale="Attach corroborating evidence without replacing citations.",
        ),
    )

    assert claim_artifact_digest(_read_claim(instance, up_id)).tagged == old_digest
    head_before = instance.accepted_coordinate().git_oid
    outcome = _repin(instance, targets=(down_id,))
    assert outcome.status == "unchanged"
    assert outcome.repinned == ()
    assert outcome.blocked == ()
    assert instance.accepted_coordinate().git_oid == head_before
    assert _based_on_map(instance, down_id) == {up_id: old_digest}
