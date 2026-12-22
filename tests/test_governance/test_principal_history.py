"""PB-D governed principal lifecycle and exact-root replay tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from cruxible_client.contracts.attestations import verify_candidate_approvals
from cruxible_client.contracts.errors import (
    ApprovalIntegrityError,
    PrincipalIntegrityError,
    ProposalAdmissionError,
    SettlementIntegrityError,
)
from cruxible_client.contracts.principals import (
    PrincipalRegistrySnapshot,
    principal_registry_from_tree,
)
from cruxible_client.contracts.types import PrincipalRecord
from cruxible_core.governance.keys import GeneratedKeyMaterial, generate_client_principal_key
from cruxible_core.ledger.bootstrap import render_principal
from cruxible_core.proposals.proposals import AuthenticatedActor, ProposalAdmissionRequest
from cruxible_core.proposals.settlement import ChangeActorBinding, prepare_generation
from cruxible_core.runtime.instance import PlaybillInstance
from tests.core_support._support import FIXED_TIMESTAMP, generate_client, initialize_local
from tests.test_ledger.test_activation import _candidate, _sign

ROOT = "sha256:" + "11" * 32


def _static_principal(principal_id: str, roles: tuple[str, ...]) -> PrincipalRecord:
    return PrincipalRecord(
        principal_id=principal_id,
        public_key=(principal_id.encode().hex() + "00" * 32)[:64],
        kind=roles[0] if roles[0] in {"daemon", "recovery"} else "ordinary",
    )


def test_registry_replays_canonical_principals_at_exact_root() -> None:
    daemon = _static_principal("daemon", ("daemon",))
    owner = _static_principal("owner", ("owner",))
    snapshot = principal_registry_from_tree(
        {
            "principals/daemon.json": render_principal(daemon),
            "principals/owner.json": render_principal(owner),
            "documents/ignored.json": b"{}\n",
        },
        semantic_root=ROOT,
    )

    assert snapshot.require_active("owner") == owner
    assert snapshot.key_history_reference("owner") == f"principals/owner.json@{ROOT}"


def test_registry_refuses_path_substitution_and_noncanonical_bytes() -> None:
    daemon = _static_principal("daemon", ("daemon",))
    owner = _static_principal("owner", ("owner",))
    with pytest.raises(PrincipalIntegrityError, match="path and identity"):
        principal_registry_from_tree(
            {
                "principals/daemon.json": render_principal(daemon),
                "principals/other.json": render_principal(owner),
            },
            semantic_root=ROOT,
        )
    with pytest.raises(PrincipalIntegrityError, match="not canonical"):
        principal_registry_from_tree(
            {
                "principals/daemon.json": render_principal(daemon),
                "principals/owner.json": render_principal(owner).replace(b":", b": ", 1),
            },
            semantic_root=ROOT,
        )


def test_registry_refuses_duplicate_principal_ids() -> None:
    daemon = _static_principal("daemon", ("daemon",))
    owner = _static_principal("owner", ("owner",))
    duplicate_owner = owner.model_copy(update={"public_key": "ab" * 32})

    with pytest.raises(ValueError, match="sorted and unique"):
        PrincipalRegistrySnapshot(
            semantic_root=ROOT,
            principals=(daemon, owner, duplicate_owner),
        )


def test_principal_proposal_refuses_a_public_key_duplicated_from_the_registry(
    tmp_path: Path,
) -> None:
    instance, _owner = initialize_local(tmp_path)
    base = instance.accepted_coordinate()
    daemon = instance._recovered.head.principals.require_active("daemon")
    mallory = PrincipalRecord(
        principal_id="mallory",
        public_key=daemon.public_key,
        kind="ordinary",
    )
    tree = {
        **instance._ledger.read_tree(base.git_oid),
        "principals/mallory.json": render_principal(mallory),
    }

    result = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="owner"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/register-mallory",
            proposed_base_oid=base.git_oid,
        ),
        candidate_tree=tree,
        timestamp="2026-08-12T14:59:00.000000Z",
    )

    assert result.candidate is None
    assert tuple(item.code for item in result.evaluation.diagnostics) == (
        "cruxible.principal.registry_invalid",
    )


def _cloud_instance(tmp_path: Path, *, independent: bool = False):
    managed = tmp_path / "managed"
    owner = generate_client(
        tmp_path,
        managed_root=managed,
        principal_id="owner",
        roles=("owner",),
    )
    recovery = generate_client(
        tmp_path,
        managed_root=managed,
        principal_id="recovery",
        roles=("recovery",),
    )
    reviewer = generate_client(
        tmp_path,
        managed_root=managed,
        principal_id="reviewer",
        roles=("reviewer",),
    )
    backup = generate_client(
        tmp_path,
        managed_root=managed,
        principal_id="backup-reviewer",
        roles=("reviewer",),
    )
    instance = PlaybillInstance.initialize(
        managed,
        instance_id="inst_principal_history",
        require_independent_approval=independent,
        client_principals=(
            owner.principal,
            reviewer.principal,
            backup.principal,
            recovery.principal,
        ),
        workspace_roots=(tmp_path / "workspace",),
        operating_profile="cloud",
        timestamp=FIXED_TIMESTAMP,
    )
    return instance, owner, recovery


def _replacement_key(
    tmp_path: Path,
    instance: PlaybillInstance,
    *,
    custody_name: str,
    principal_id: str,
    roles: tuple[str, ...],
) -> GeneratedKeyMaterial:
    return generate_client_principal_key(
        tmp_path / custody_name,
        principal_id=principal_id,
        kind="recovery" if roles == ("recovery",) else "ordinary",
        forbidden_roots=(instance.root, tmp_path / "workspace"),
    )


def _settle_transition(
    instance: PlaybillInstance,
    *,
    actor: GeneratedKeyMaterial,
    approver: GeneratedKeyMaterial,
    proposed: PrincipalRecord,
    timestamp: str,
) -> PlaybillInstance:
    base = instance.accepted_coordinate()
    path = f"principals/{proposed.principal_id}.json"
    tree = {**instance._ledger.read_tree(base.git_oid), path: render_principal(proposed)}
    result = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id=actor.principal.principal_id),
        request=ProposalAdmissionRequest(
            target_ref=(
                f"refs/proposals/{actor.principal.principal_id}/principal-{proposed.principal_id}"
            ),
            proposed_base_oid=base.git_oid,
        ),
        candidate_tree=tree,
        timestamp=timestamp,
    )
    assert result.candidate is not None, result.evaluation.diagnostics
    candidate = result.candidate
    # The daemon settles the tree evaluation re-committed, which is the only tree
    # carrying the derivative cards settlement re-derives. The negative case below
    # keeps its own oracle: it must refuse on the approval law, not the card law.
    assert result.evaluation.evaluated_tree_oid is not None
    settled_tree = instance.proposal_tree(result.evaluation.evaluated_tree_oid)
    # The transition the principal law classified travels in its member law
    # evidence, where every other member kind's law result travels, rather than
    # in a field only the singleton candidate shape had room for.
    assert candidate.members[0].artifact_kind == "principal-lifecycle"
    assert candidate.law_evidence[0].result["governance_operation"] in {
        "register",
        "rotate",
        "revoke",
        "recover",
    }
    with pytest.raises(SettlementIntegrityError, match="cryptographically approve"):
        prepare_generation(
            instance._ledger,
            base=base,
            candidate_tree=settled_tree,
            candidate=candidate,
            approval_submissions=(_sign(approver, candidate.candidate_digest, base.semantic_root),),
            bodies=instance.body_store(),
            actor_binding=ChangeActorBinding(actor_id=actor.principal.principal_id),
            proposal_actor_id=actor.principal.principal_id,
            sequence=instance._recovered.head.sequence + 1,
        )
    approvals = tuple(
        sorted(
            (
                _sign(actor, candidate.candidate_digest, base.semantic_root),
                _sign(approver, candidate.candidate_digest, base.semantic_root),
            ),
            key=lambda item: item.attestation.signer_id,
        )
    )
    bundle = prepare_generation(
        instance._ledger,
        base=base,
        candidate_tree=settled_tree,
        candidate=candidate,
        approval_submissions=approvals,
        bodies=instance.body_store(),
        actor_binding=ChangeActorBinding(actor_id=actor.principal.principal_id),
        proposal_actor_id=actor.principal.principal_id,
        sequence=instance._recovered.head.sequence + 1,
    )
    publisher = instance.activation_publisher()
    projection = publisher.prebuild(bundle, base=base)
    assert publisher.activate(bundle, projection, base=base).status == "accepted"
    return PlaybillInstance.open(instance.root, trust_root=instance.trust_root)


def test_owner_rotation_and_recovery_replacement_replay_exact_key_roots(
    tmp_path: Path,
) -> None:
    instance, owner, recovery = _cloud_instance(tmp_path)
    rotated_owner = _replacement_key(
        tmp_path,
        instance,
        custody_name="owner-rotated",
        principal_id="owner",
        roles=("owner",),
    )
    instance = _settle_transition(
        instance,
        actor=owner,
        approver=recovery,
        proposed=rotated_owner.principal,
        timestamp="2026-08-12T15:00:00.000000Z",
    )
    # Creation's base kit is generation 1; the rotation is generation 2.
    assert instance._recovered.head.sequence == 2
    assert instance._recovered.head.principals.require_active("owner") == rotated_owner.principal

    recovered_owner = _replacement_key(
        tmp_path,
        instance,
        custody_name="owner-recovered",
        principal_id="owner",
        roles=("owner",),
    )
    instance = _settle_transition(
        instance,
        actor=recovery,
        approver=rotated_owner,
        proposed=recovered_owner.principal,
        timestamp="2026-08-12T15:01:00.000000Z",
    )
    assert instance._recovered.head.sequence == 3
    assert instance._recovered.head.principals.require_active("owner") == recovered_owner.principal
    assert instance._recovered.history[0].principals.require_active("owner") == owner.principal
    assert instance._recovered.history[1].principals.require_active("owner") == owner.principal
    assert (
        instance._recovered.history[2].principals.require_active("owner") == rotated_owner.principal
    )

    base, tree, document_candidate = _candidate(instance)
    with pytest.raises(ApprovalIntegrityError, match="recovery principals cannot approve"):
        prepare_generation(
            instance._ledger,
            base=base,
            candidate_tree=tree,
            candidate=document_candidate,
            approval_submissions=(
                _sign(recovery, document_candidate.candidate_digest, base.semantic_root),
            ),
            bodies=instance.body_store(),
            actor_binding=ChangeActorBinding(actor_id="recovery"),
            proposal_actor_id="recovery",
            sequence=instance._recovered.head.sequence + 1,
        )


def test_owner_registration_and_revocation_make_old_reviewer_key_inactive(
    tmp_path: Path,
) -> None:
    instance, owner, recovery = _cloud_instance(tmp_path)
    reviewer = _replacement_key(
        tmp_path,
        instance,
        custody_name="reviewer-custody",
        principal_id="reviewer",
        roles=("reviewer",),
    )
    newcomer = _replacement_key(
        tmp_path,
        instance,
        custody_name="new-reviewer-custody",
        principal_id="new-reviewer",
        roles=("reviewer",),
    )
    base = instance.accepted_coordinate()
    recovery_attempt = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="recovery"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/recovery/register-new-reviewer",
            proposed_base_oid=base.git_oid,
        ),
        candidate_tree={
            **instance.tree_at(base.git_oid),
            "principals/new-reviewer.json": render_principal(newcomer.principal),
        },
        timestamp="2026-08-12T15:59:00.000000Z",
    )
    assert recovery_attempt.candidate is None
    assert recovery_attempt.evaluation.diagnostics[0].code == (
        "cruxible.principal.transition_unauthorized"
    )
    instance = _settle_transition(
        instance,
        actor=recovery,
        approver=owner,
        proposed=reviewer.principal,
        timestamp="2026-08-12T16:00:00.000000Z",
    )
    assert instance._recovered.head.principals.require_active("reviewer") == reviewer.principal

    instance = _settle_transition(
        instance,
        actor=reviewer,
        approver=owner,
        proposed=reviewer.principal.model_copy(update={"status": "revoked"}),
        timestamp="2026-08-12T16:01:00.000000Z",
    )
    reviewer_record = next(
        record
        for record in instance._recovered.head.principals.principals
        if record.principal_id == "reviewer"
    )
    assert reviewer_record.status == "revoked"

    base, tree, document_candidate = _candidate(instance)
    submissions = (_sign(reviewer, document_candidate.candidate_digest, base.semantic_root),)
    with pytest.raises(ApprovalIntegrityError, match="not active"):
        prepare_generation(
            instance._ledger,
            base=base,
            candidate_tree=tree,
            candidate=document_candidate,
            approval_submissions=submissions,
            bodies=instance.body_store(),
            actor_binding=ChangeActorBinding(actor_id="owner"),
            proposal_actor_id="owner",
            sequence=instance._recovered.head.sequence + 1,
        )


def test_ordinary_actor_cannot_revoke_recovery_and_unconfigured_key_cannot_act(
    tmp_path: Path,
) -> None:
    instance, owner, recovery = _cloud_instance(tmp_path)
    base = instance.accepted_coordinate()
    revoked = recovery.principal.model_copy(update={"status": "revoked"})
    tree = {
        **instance._ledger.read_tree(base.git_oid),
        "principals/recovery.json": render_principal(revoked),
    }
    result = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="owner"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/revoke-last-recovery",
            proposed_base_oid=base.git_oid,
        ),
        candidate_tree=tree,
        timestamp="2026-08-12T17:00:00.000000Z",
    )
    assert result.candidate is None
    assert result.evaluation.diagnostics[0].code == "cruxible.principal.transition_unauthorized"

    local_root = tmp_path / "managed-local"
    local_owner = generate_client(
        tmp_path,
        managed_root=local_root,
        principal_id="local-owner",
        roles=("owner",),
    )
    local_reviewer = generate_client(
        tmp_path,
        managed_root=local_root,
        principal_id="local-reviewer",
        roles=("reviewer",),
    )
    local = PlaybillInstance.initialize(
        local_root,
        instance_id="inst_no_recovery",
        client_principals=(local_owner.principal, local_reviewer.principal),
        workspace_roots=(tmp_path / "workspace",),
        timestamp=FIXED_TIMESTAMP,
    )
    replacement = _replacement_key(
        tmp_path,
        local,
        custody_name="local-owner-replacement",
        principal_id="local-owner",
        roles=("owner",),
    )
    local_base = local.accepted_coordinate()
    local_tree = {
        **local._ledger.read_tree(local_base.git_oid),
        "principals/local-owner.json": render_principal(replacement.principal),
    }
    with pytest.raises(ProposalAdmissionError, match="creator_principal_invalid"):
        local.proposal_service().submit(
            actor=AuthenticatedActor(actor_id="recovery"),
            request=ProposalAdmissionRequest(
                target_ref="refs/proposals/recovery/invented-recovery",
                proposed_base_oid=local_base.git_oid,
            ),
            candidate_tree=local_tree,
            timestamp="2026-08-12T17:01:00.000000Z",
        )


def test_revoked_key_needs_fresh_material_and_principal_kind_stays_immutable(
    tmp_path: Path,
) -> None:
    managed = tmp_path / "managed-key-invariants"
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
    third = generate_client(
        tmp_path,
        managed_root=managed,
        principal_id="third",
        roles=("reviewer",),
    )
    recovery = generate_client(
        tmp_path,
        managed_root=managed,
        principal_id="recovery",
        roles=("recovery",),
    )
    instance = PlaybillInstance.initialize(
        managed,
        instance_id="inst_key_invariants",
        client_principals=(
            owner.principal,
            reviewer.principal,
            third.principal,
            recovery.principal,
        ),
        workspace_roots=(tmp_path / "workspace",),
        timestamp=FIXED_TIMESTAMP,
    )

    def propose(
        label: str,
        proposed: PrincipalRecord,
        *,
        actor: GeneratedKeyMaterial = owner,
    ):
        base = instance.accepted_coordinate()
        path = f"principals/{proposed.principal_id}.json"
        return instance.proposal_service().submit(
            actor=AuthenticatedActor(actor_id=actor.principal.principal_id),
            request=ProposalAdmissionRequest(
                target_ref=f"refs/proposals/{actor.principal.principal_id}/{label}",
                proposed_base_oid=base.git_oid,
            ),
            candidate_tree={
                **instance.tree_at(base.git_oid),
                path: render_principal(proposed),
            },
            timestamp="2026-08-12T18:00:00.000000Z",
        )

    replacement_with_changed_kind = _replacement_key(
        tmp_path,
        instance,
        custody_name="third-role-change",
        principal_id="third",
        roles=("recovery",),
    )
    role_change = propose(
        "change-dormant-role",
        replacement_with_changed_kind.principal,
        actor=third,
    )
    assert role_change.candidate is None
    assert role_change.evaluation.diagnostics[0].code == (
        "cruxible.principal.transition_unauthorized"
    )

    recovery_escalation = _replacement_key(
        tmp_path,
        instance,
        custody_name="recovery-role-change",
        principal_id="recovery",
        roles=("owner",),
    )
    role_escalation = propose(
        "recovery-role-escalation",
        recovery_escalation.principal,
        actor=recovery,
    )
    assert role_escalation.candidate is None
    assert role_escalation.evaluation.diagnostics[0].code == (
        "cruxible.principal.transition_unauthorized"
    )

    swapped_key = _replacement_key(
        tmp_path,
        instance,
        custody_name="third-revoke-swap",
        principal_id="third",
        roles=("reviewer",),
    )
    swapped_revocation = propose(
        "revoke-with-key-swap",
        swapped_key.principal.model_copy(update={"status": "revoked"}),
    )
    assert swapped_revocation.candidate is None
    assert swapped_revocation.evaluation.diagnostics[0].code == (
        "cruxible.principal.transition_unauthorized"
    )

    revoked = third.principal.model_copy(update={"status": "revoked"})
    instance = _settle_transition(
        instance,
        actor=owner,
        approver=reviewer,
        proposed=revoked,
        timestamp="2026-08-12T18:01:00.000000Z",
    )
    revoked_record = next(
        item
        for item in instance._recovered.head.principals.principals
        if item.principal_id == "third"
    )
    assert revoked_record.status == "revoked"

    same_key_rearm = propose("rearm-revoked-key", third.principal)
    assert same_key_rearm.candidate is None
    assert same_key_rearm.evaluation.diagnostics[0].code == (
        "cruxible.principal.transition_unauthorized"
    )

    fresh_third = _replacement_key(
        tmp_path,
        instance,
        custody_name="third-fresh-recovery",
        principal_id="third",
        roles=("reviewer",),
    )
    assert propose("ordinary-rearm", fresh_third.principal).candidate is None
    assert propose("reuse-key", third.principal, actor=recovery).candidate is None
    instance = _settle_transition(
        instance,
        actor=recovery,
        approver=reviewer,
        proposed=fresh_third.principal,
        timestamp="2026-08-12T18:02:00.000000Z",
    )
    assert instance._recovered.head.principals.require_active("third") == (fresh_third.principal)
    assert fresh_third.principal.public_key != third.principal.public_key


@pytest.mark.parametrize("target", ["reviewer", "recovery", "extra-recovery"])
def test_ordinary_actor_cannot_rekey_another_or_bypass_recovery(
    tmp_path: Path, target: str
) -> None:
    instance, owner, _ = _cloud_instance(tmp_path)
    base = instance.accepted_coordinate()
    proposed = _replacement_key(
        tmp_path,
        instance,
        custody_name="replacement",
        principal_id=target,
        roles=("reviewer",) if target == "reviewer" else ("recovery",),
    )
    result = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id=owner.principal.principal_id),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/replace-key",
            proposed_base_oid=base.git_oid,
        ),
        candidate_tree={
            **instance.tree_at(base.git_oid),
            f"principals/{target}.json": render_principal(proposed.principal),
        },
        timestamp="2026-08-12T19:00:00.000000Z",
    )
    assert result.candidate is None
    assert result.evaluation.diagnostics[0].code == "cruxible.principal.transition_unauthorized"
    assert instance.accepted_coordinate() == base


def test_independent_recovery_needs_an_ordinary_countersignature(tmp_path: Path) -> None:
    instance, owner, recovery = _cloud_instance(tmp_path, independent=True)
    base = instance.accepted_coordinate()
    proposed = _replacement_key(
        tmp_path,
        instance,
        custody_name="replacement",
        principal_id="reviewer",
        roles=("reviewer",),
    )
    result = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="recovery"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/recovery/reviewer",
            proposed_base_oid=base.git_oid,
        ),
        candidate_tree={
            **instance.tree_at(base.git_oid),
            "principals/reviewer.json": render_principal(proposed.principal),
        },
        timestamp="2026-08-12T19:00:00.000000Z",
    )
    candidate = result.candidate
    assert candidate is not None
    proof = _sign(recovery, candidate.candidate_digest, base.semantic_root)
    with pytest.raises(ApprovalIntegrityError, match="requirement_unsatisfied"):
        verify_candidate_approvals(
            candidate,
            (proof,),
            principals=instance._recovered.head.principals,
            creator_principal_id="recovery",
            purpose="principal-lifecycle",
        )
    second = _sign(owner, candidate.candidate_digest, base.semantic_root)
    assert (
        len(
            verify_candidate_approvals(
                candidate,
                (second, proof),
                principals=instance._recovered.head.principals,
                creator_principal_id="recovery",
                purpose="principal-lifecycle",
            )
        )
        == 2
    )


def test_pre_guard_recovery_generation_replays_with_identical_coordinate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cruxible_core.governance import principal_lifecycle

    instance, owner, recovery = _cloud_instance(tmp_path)
    replacement = _replacement_key(
        tmp_path,
        instance,
        custody_name="old",
        principal_id="reviewer",
        roles=("reviewer",),
    )
    # Construct the old, signed on-disk history under its original rule. Replay
    # below receives no test override and must reproduce all roots exactly.
    classify = principal_lifecycle._classify

    def historical(*args, **kwargs):
        kwargs["replaying_accepted"] = True
        return classify(*args, **kwargs)

    with monkeypatch.context() as old:
        old.setattr(principal_lifecycle, "_classify", historical)
        instance = _settle_transition(
            instance,
            actor=owner,
            approver=recovery,
            proposed=replacement.principal,
            timestamp="2026-08-12T19:00:00.000000Z",
        )
    before = instance.accepted_coordinate()
    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert reopened.accepted_coordinate() == before
    assert reopened._recovered.head.principals.require_active("reviewer") == replacement.principal


@pytest.mark.parametrize("independent", [False, True])
def test_recovery_principal_can_rotate_own_key_and_gains_no_other_action(
    tmp_path: Path, independent: bool
) -> None:
    instance, owner, recovery = _cloud_instance(tmp_path, independent=independent)
    rotated = _replacement_key(
        tmp_path,
        instance,
        custody_name="recovery-rotated",
        principal_id="recovery",
        roles=("recovery",),
    )
    base = instance.accepted_coordinate()
    admitted = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="recovery"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/recovery/rotate-self",
            proposed_base_oid=base.git_oid,
        ),
        candidate_tree={
            **instance.tree_at(base.git_oid),
            "principals/recovery.json": render_principal(rotated.principal),
        },
        timestamp="2026-08-12T19:10:00.000000Z",
    )
    from cruxible_core.service.authoring.documents import (
        service_activate_playbill_proposal,
        service_submit_playbill_approval,
    )

    assert admitted.candidate is not None, admitted.evaluation
    assert admitted.candidate.law_evidence[0].result["governance_operation"] == "rotate"
    proposal_id = admitted.admission.proposal_id

    if independent:
        # Recovery signature alone is insufficient under independent approval.
        receipt = service_submit_playbill_approval(
            instance,
            proposal_id=proposal_id,
            attestation=_sign(
                recovery, admitted.candidate.candidate_digest, base.semantic_root
            ).attestation,
            authenticated_submitter="recovery",
            activate_when_complete=False,
        )
        assert receipt.activation is None
        final_receipt = service_submit_playbill_approval(
            instance,
            proposal_id=proposal_id,
            attestation=_sign(
                owner, admitted.candidate.candidate_digest, base.semantic_root
            ).attestation,
            authenticated_submitter="owner",
            activate_when_complete=True,
            may_activate=True,
        )
        assert final_receipt.activation is not None
        assert final_receipt.activation.status == "accepted"
        settled_oid = final_receipt.activation.accepted_coordinate.git_oid
    else:
        service_submit_playbill_approval(
            instance,
            proposal_id=proposal_id,
            attestation=_sign(
                recovery, admitted.candidate.candidate_digest, base.semantic_root
            ).attestation,
            authenticated_submitter="recovery",
            activate_when_complete=False,
        )
        activation = service_activate_playbill_proposal(
            instance,
            proposal_id=proposal_id,
            activated_by="recovery",
        )
        assert activation.status == "accepted"
        settled_oid = activation.accepted_coordinate.git_oid

    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert reopened.accepted_coordinate().git_oid == settled_oid
    assert reopened._recovered.head.principals.require_active("recovery") == rotated.principal

    if not independent:
        head = reopened.accepted_coordinate()
        head_tree = reopened.tree_at(head.git_oid)

        def submit_disallowed(
            name: str, *, actor_id: str, target_path: str, record: PrincipalRecord
        ) -> None:
            res = reopened.proposal_service().submit(
                actor=AuthenticatedActor(actor_id=actor_id),
                request=ProposalAdmissionRequest(
                    target_ref=f"refs/proposals/{actor_id}/{name}",
                    proposed_base_oid=head.git_oid,
                ),
                candidate_tree={**head_tree, target_path: render_principal(record)},
                timestamp="2026-08-12T19:20:00.000000Z",
            )
            assert res.candidate is None
            assert res.evaluation.diagnostics[0].code == (
                "cruxible.principal.transition_unauthorized"
            )

        # Recovery actor gains no other action: cannot revoke self, revoke another,
        # register an ordinary principal, or register a second recovery principal.
        submit_disallowed(
            "revoke-self",
            actor_id="recovery",
            target_path="principals/recovery.json",
            record=rotated.principal.model_copy(update={"status": "revoked"}),
        )
        submit_disallowed(
            "revoke-owner",
            actor_id="recovery",
            target_path="principals/owner.json",
            record=owner.principal.model_copy(update={"status": "revoked"}),
        )
        new_ordinary = _replacement_key(
            tmp_path, reopened, custody_name="extra-ord", principal_id="extra", roles=("reviewer",)
        )
        submit_disallowed(
            "register-ordinary",
            actor_id="recovery",
            target_path="principals/extra.json",
            record=new_ordinary.principal,
        )
        second_recovery = _replacement_key(
            tmp_path,
            reopened,
            custody_name="extra-rec",
            principal_id="recovery2",
            roles=("recovery",),
        )
        submit_disallowed(
            "register-second-recovery-by-recovery",
            actor_id="recovery",
            target_path="principals/recovery2.json",
            record=second_recovery.principal,
        )
        # Ordinary actor still cannot register a second recovery principal or replace recovery.
        submit_disallowed(
            "register-second-recovery-by-owner",
            actor_id="owner",
            target_path="principals/recovery2.json",
            record=second_recovery.principal,
        )
        another_recovery_key = _replacement_key(
            tmp_path,
            reopened,
            custody_name="owner-swap-rec",
            principal_id="recovery",
            roles=("recovery",),
        )
        submit_disallowed(
            "ordinary-replace-recovery",
            actor_id="owner",
            target_path="principals/recovery.json",
            record=another_recovery_key.principal,
        )
