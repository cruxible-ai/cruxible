"""Recompilation agrees with fresh lowering at the head and never lowers at the old base."""

from pathlib import Path

import pytest

from cruxible_client.contracts.errors import ProposalStale
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_core.authoring.preflight import compute_preflight
from cruxible_core.proposals.proposals import AuthenticatedActor, ProposalResult
from cruxible_core.service.change_preview import preview_guards
from cruxible_core.service.proposals.proposals import _proposal_result
from cruxible_core.service.proposals.recompile import recompile_proposal
from tests.core_support._support import initialize_local
from tests.test_authoring.test_authoring_change_set_intents import (
    TIMESTAMP,
    _accept,
    _change_set,
    _claim,
    _coordinator,
    _create,
    _seed,
)


def test_recompile_matches_fresh_at_head_and_preserves_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, owner = initialize_local(tmp_path)
    _seed(instance, owner)
    coordinator = _coordinator(instance)
    actor = AuthenticatedActor(actor_id="owner")
    intent = coordinator.create(
        actor=actor, payload=_change_set(_claim()), canonical_timestamp=TIMESTAMP
    ).intent
    submitted = coordinator.submit(intent.intent_id, actor=actor)
    assert submitted.status.proposal_id is not None
    source = _proposal_result(instance, submitted.status.proposal_id)
    moving = coordinator.create(
        actor=actor, payload=_change_set(_create("elsewhere")), canonical_timestamp=TIMESTAMP
    ).intent
    _accept(instance, owner, coordinator, moving.intent_id, actor)
    head = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    # Recompilation must never consult the stale lowering base. Reference pins
    # (absent in this case) may independently anchor to historical coordinates.
    original = instance.immutable_tree_at

    def tree_at(oid: str):  # type: ignore[no-untyped-def]
        assert oid != intent.base_coordinate.git_oid
        return original(oid)

    monkeypatch.setattr(instance, "immutable_tree_at", tree_at)
    with preview_guards(True):
        oracle = compute_preflight(
            instance, intent=intent.model_copy(update={"base_coordinate": head}), actor=actor
        )
    from cruxible_core.authoring.store import AuthoringIntentStore

    def population(*args: object, **kwargs: object) -> None:
        pytest.fail("recompilation enumerated the intent population")

    with monkeypatch.context() as bounded:
        for name in ("_intent_directories", "_finished_receipts", "_recover_creating_directories"):
            bounded.setattr(AuthoringIntentStore, name, population)
        result = recompile_proposal(instance, source)
    assert result is not None and isinstance(result.proposal, ProposalResult)
    assert oracle.evaluation is not None
    assert result.proposal.candidate is not None and oracle.evaluation.candidate is not None
    assert result.proposal.candidate.members == oracle.evaluation.candidate.members
    assert result.proposal.admission.admitted_at == intent.canonical_timestamp
    assert result.proposal.admission.readmits is not None
    assert result.proposal.admission.readmits.source_proposal_id == source.admission.proposal_id
    withdrawal = instance.proposal_evidence().read_withdrawal(source.admission.proposal_id)
    assert (
        withdrawal is not None and withdrawal.superseded_by == result.proposal.admission.proposal_id
    )
    assert (
        instance.proposal_evidence().read_admission(source.admission.proposal_id)
        == source.admission
    )


@pytest.mark.parametrize("failure", ("missing", "invalid", "disk_full", "permission"))
def test_unavailable_input_is_stale_but_storage_faults_propagate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    import errno

    from pydantic import ValidationError

    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.authoring.store import AuthoringIntentStoreError

    instance, owner = initialize_local(tmp_path)
    _seed(instance, owner)
    coordinator = _coordinator(instance)
    actor = AuthenticatedActor(actor_id="owner")
    intent = coordinator.create(
        actor=actor, payload=_change_set(_claim()), canonical_timestamp=TIMESTAMP
    ).intent
    submitted = coordinator.submit(intent.intent_id, actor=actor)
    assert submitted.status.proposal_id is not None
    source = _proposal_result(instance, submitted.status.proposal_id)

    error: Exception
    if failure == "missing":
        error = AuthoringIntentStoreError("pruned")
    elif failure == "invalid":
        try:
            ArtifactIdentity(kind="invalid kind", name="example")
        except ValidationError as exc:
            error = exc
    else:
        error = OSError(errno.ENOSPC if failure == "disk_full" else errno.EACCES, failure)

    def missing(*args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr(
        type(AuthoringIntentCoordinator.for_instance(instance).store), "get", missing
    )
    before = instance.proposal_evidence().list_admissions()
    if isinstance(error, OSError):
        with pytest.raises(OSError) as fault:
            recompile_proposal(instance, source)
        assert fault.value is error
    else:
        with pytest.raises(ProposalStale) as refusal:
            recompile_proposal(instance, source)
        assert refusal.value.reason == "input_unavailable"
    assert instance.proposal_evidence().list_admissions() == before
    assert instance.proposal_evidence().read_withdrawal(source.admission.proposal_id) is None


def test_bug_s3_01_deferred_many_slot_add_recompile_across_occupancy_and_controls(
    tmp_path: Path,
) -> None:
    """BUG-S3-01: operational ``coexisting_many_members`` lets deferred ``many``-slot
    ``AddChange`` proposals recompile and activate cleanly across empty base, previously
    retired base, and all-retired-in-same-tx cases while preserving duplicate-value and
    ``SetChange`` conflict refusals.
    """
    from cruxible_client.contracts.claim_reads import ClaimReadBatchRequest
    from cruxible_client.contracts.errors import ProposalStale as ClientProposalStale
    from cruxible_client.contracts.write import (
        AddChange,
        RetireChange,
        SetChange,
        SlotRef,
        WriteRequest,
    )
    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.claims.claim_reads import service_read_claim_batch
    from cruxible_core.storage.cas import BodyAccessContext
    from tests.core_support._write_support import KIND, caller, seed_write_surface

    wi1 = f"{KIND}/wi-1"
    wi2 = f"{KIND}/wi-2"
    wi3 = f"{KIND}/wi-3"

    read_access = BodyAccessContext(
        principal_id="owner", can_read_body=True, can_read_restricted=True
    )

    def _slot_values(inst, subject: str, field: str) -> set[str]:  # type: ignore[no-untyped-def]
        batch = service_read_claim_batch(
            inst,
            request=ClaimReadBatchRequest(
                subject_paths=(f"subjects/{subject}.json",),
                predicates=(f"{KIND}.{field}",),
            ),
            access=read_access,
        )
        vals: set[str] = set()
        for view in batch.claims:
            stmt = next(
                fact["value"]
                for fact in view.facts
                if fact["schema_id"] == "cruxible.claim.statement"
            )
            obj = stmt["object"]
            if obj.get("kind") == "subject":
                addr = obj["address"]
                vals.add(str(addr["artifact_path"]).removeprefix("subjects/").removesuffix(".json"))
            elif "value" in obj:
                vals.add(str(obj["value"]))
        return vals

    def _make(name: str):  # type: ignore[no-untyped-def]
        d = tmp_path / name
        d.mkdir(parents=True, exist_ok=True)
        return seed_write_surface(d)

    # --- Case 2a: Empty many slot at base + deferred AddChange(wi2) + concurrent AddChange(wi3) ---
    inst_a, _owner_a = _make("case_2a")
    w_def_a = service_playbill_write(
        inst_a,
        request=WriteRequest(
            because="Deferred add wi2 to empty many slot",
            changes=(AddChange(subject=wi1, field="governs", value=wi2),),
            accept="never",
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_def_a.status == "awaiting_approval" and w_def_a.proposal is not None
    w_conc_a = service_playbill_write(
        inst_a,
        request=WriteRequest(
            because="Concurrent distinct add wi3",
            changes=(AddChange(subject=wi1, field="governs", value=wi3),),
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_conc_a.status == "accepted"
    src_a = _proposal_result(inst_a, w_def_a.proposal.proposal_id)
    prev_a = recompile_proposal(inst_a, src_a, preview=True)
    assert prev_a is not None
    act_a = service_activate_playbill_proposal(
        inst_a,
        proposal_id=w_def_a.proposal.proposal_id,
        activated_by="owner",
    )
    assert act_a.model_dump(mode="json").get("status") == "accepted"
    assert {wi2, wi3}.issubset(_slot_values(inst_a, wi1, "governs"))

    # --- Case 2b: Previously retired many slot + deferred Add(wi2) + concurrent Add(wi3) ---
    inst_b, _owner_b = _make("case_2b")
    w_seed_b = service_playbill_write(
        inst_b,
        request=WriteRequest(
            because="Seed wi1 in governs",
            changes=(AddChange(subject=wi1, field="governs", value=wi1),),
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_seed_b.status == "accepted" and w_seed_b.changes[0].claim is not None
    w_ret_b = service_playbill_write(
        inst_b,
        request=WriteRequest(
            because="Retire wi1 so slot is empty again",
            changes=(RetireChange(target=w_seed_b.changes[0].claim, reason="was-rescinded"),),
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_ret_b.status == "accepted"
    w_def_b = service_playbill_write(
        inst_b,
        request=WriteRequest(
            because="Deferred add wi2 after retirement",
            changes=(AddChange(subject=wi1, field="governs", value=wi2),),
            accept="never",
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_def_b.status == "awaiting_approval" and w_def_b.proposal is not None
    w_conc_b = service_playbill_write(
        inst_b,
        request=WriteRequest(
            because="Concurrent distinct add wi3",
            changes=(AddChange(subject=wi1, field="governs", value=wi3),),
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_conc_b.status == "accepted"
    act_b = service_activate_playbill_proposal(
        inst_b,
        proposal_id=w_def_b.proposal.proposal_id,
        activated_by="owner",
    )
    assert act_b.model_dump(mode="json").get("status") == "accepted"
    assert {wi2, wi3}.issubset(_slot_values(inst_b, wi1, "governs"))

    # --- Case 2c: All base Claims retired in same tx + Add(wi2) + concurrent Add(wi3) ---
    inst_c, _owner_c = _make("case_2c")
    w_seed_c = service_playbill_write(
        inst_c,
        request=WriteRequest(
            because="Seed sole live member wi1",
            changes=(AddChange(subject=wi1, field="governs", value=wi1),),
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_seed_c.status == "accepted"
    w_def_c = service_playbill_write(
        inst_c,
        request=WriteRequest(
            because="Retire sole wi1 and add wi2 in same tx",
            changes=(
                RetireChange(
                    target=SlotRef(subject=wi1, field="governs", value=wi1),
                    reason="superseded",
                ),
                AddChange(subject=wi1, field="governs", value=wi2),
            ),
            accept="never",
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_def_c.status == "awaiting_approval" and w_def_c.proposal is not None
    w_conc_c = service_playbill_write(
        inst_c,
        request=WriteRequest(
            because="Concurrent distinct add wi3",
            changes=(AddChange(subject=wi1, field="governs", value=wi3),),
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_conc_c.status == "accepted"
    act_c = service_activate_playbill_proposal(
        inst_c,
        proposal_id=w_def_c.proposal.proposal_id,
        activated_by="owner",
    )
    assert act_c.model_dump(mode="json").get("status") == "accepted"
    vals_c = _slot_values(inst_c, wi1, "governs")
    assert {wi2, wi3}.issubset(vals_c) and wi1 not in vals_c

    # --- Negative Control 1: Duplicate same-value concurrent AddChange(wi2) still refuses ---
    inst_dup, _owner_dup = _make("case_dup")
    w_def_dup = service_playbill_write(
        inst_dup,
        request=WriteRequest(
            because="Deferred add wi2",
            changes=(AddChange(subject=wi1, field="governs", value=wi2),),
            accept="never",
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_def_dup.proposal is not None
    w_conc_dup = service_playbill_write(
        inst_dup,
        request=WriteRequest(
            because="Concurrent SAME-VALUE add wi2",
            changes=(AddChange(subject=wi1, field="governs", value=wi2),),
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_conc_dup.status == "accepted"
    src_dup = _proposal_result(inst_dup, w_def_dup.proposal.proposal_id)
    with pytest.raises((ProposalStale, ClientProposalStale)) as dup_exc:
        recompile_proposal(inst_dup, src_dup, preview=True)
    assert dup_exc.value.reason == "changed_since_base"

    # --- Negative Control 2: Single-valued SetChange vs concurrent SetChange refuses ---
    inst_set, _owner_set = _make("case_set")
    w_def_set = service_playbill_write(
        inst_set,
        request=WriteRequest(
            because="Deferred SetChange on title",
            changes=(SetChange(subject=wi1, field="title", value="title-deferred"),),
            accept="never",
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_def_set.proposal is not None
    w_conc_set = service_playbill_write(
        inst_set,
        request=WriteRequest(
            because="Concurrent SetChange on title",
            changes=(SetChange(subject=wi1, field="title", value="title-concurrent"),),
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_conc_set.status == "accepted"
    src_set = _proposal_result(inst_set, w_def_set.proposal.proposal_id)
    with pytest.raises((ProposalStale, ClientProposalStale)):
        recompile_proposal(inst_set, src_set, preview=True)

    # --- Negative Control 3: Direct authoring intent (no coexisting_many_members) refuses ---
    inst_direct, _owner_direct = _make("case_direct")
    w_base_d = service_playbill_write(
        inst_direct,
        request=WriteRequest(
            because="Capture a valid ClaimAuthoringPayload on empty many slot",
            changes=(AddChange(subject=wi1, field="governs", value=wi2),),
            accept="never",
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_base_d.proposal is not None
    # Re-create an identical direct authoring intent WITHOUT coexisting_many_members
    # (as a non-write-verb direct authoring submission) against an empty base slot.
    from cruxible_client.contracts.authoring.models import ChangeSetAuthoringPayload
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator

    coord_d = AuthoringIntentCoordinator.for_instance(inst_direct)
    actor_d = AuthenticatedActor(actor_id="owner")
    orig_intent = next(
        it
        for it in coord_d.store.list_pending(actor_id="owner")
        if it.candidate_status.proposal_id == w_base_d.proposal.proposal_id
    )
    assert isinstance(orig_intent.payload, ChangeSetAuthoringPayload)
    direct_payload = orig_intent.payload.model_copy(
        update={"rationale": "Direct authoring submission without coexisting_many_members"}
    )
    direct_intent = coord_d.create(
        actor=actor_d,
        payload=direct_payload,
        canonical_timestamp=orig_intent.canonical_timestamp,
    ).intent
    direct_sub = coord_d.submit(direct_intent.intent_id, actor=actor_d)
    assert direct_sub.status.proposal_id is not None
    w_conc_d = service_playbill_write(
        inst_direct,
        request=WriteRequest(
            because="Concurrent distinct add wi3",
            changes=(AddChange(subject=wi1, field="governs", value=wi3),),
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_conc_d.status == "accepted"
    src_direct = _proposal_result(inst_direct, direct_sub.status.proposal_id)
    with pytest.raises((ProposalStale, ClientProposalStale)) as direct_exc:
        recompile_proposal(inst_direct, src_direct, preview=True)
    assert direct_exc.value.reason == "cruxible.authoring.existing_claim_dispositions_incomplete"


def test_r1_coexisting_many_remaps_by_identity_when_canonicalization_reorders_members(
    tmp_path: Path,
) -> None:
    """Astra R1 #4: coexisting_many_members remaps by exact pre->post canonical identity,
    never by sorted member index, so literal canonicalization that reorders ChangeSet
    members cannot mark a sibling scalar Claim instead of the `many` Claim.
    """
    import base64

    from cruxible_client.contracts.authoring.models import (
        AuthoringClaimStatement,
        ChangeSetAuthoringPayload,
        ClaimAuthoringPayload,
        SelfSourceBody,
        authoring_member_identity,
    )
    from cruxible_client.contracts.claim_types import ClaimType, claim_type_path, render_claim_type
    from cruxible_client.contracts.claims import LiteralClaimObject, SemanticAddress
    from cruxible_client.contracts.errors import ProposalStale as ClientProposalStale
    from cruxible_client.contracts.write import AddChange, SetChange, WriteRequest
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.authoring.lowering import canonical_authored_claims
    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from tests.core_support._identity_support import accept_tree
    from tests.core_support._write_support import (
        KIND,
        _claim_type,
        caller,
        seed_write_surface,
    )

    wi1 = f"{KIND}/wi-1"
    inst, _owner = seed_write_surface(tmp_path)
    canon_tag_pred = f"{KIND}.canon_tag"
    canon_ct = ClaimType.model_validate(
        {
            **_claim_type(
                "canon_tag",
                cardinality="many",
                value_type={"type": "string"},
            ).model_dump(mode="python"),
            "canonical_form": ("casefold",),
        }
    )
    accept_tree(
        inst,
        {claim_type_path(canon_tag_pred): render_claim_type(canon_ct)},
        name="add-canon-tag",
    )

    subj_addr = SemanticAddress.whole_artifact(f"subjects/{wi1}.json")
    source = SelfSourceBody(
        content_base64=base64.b64encode(b"canonicalization order test").decode("ascii")
    )

    # Find an uppercase literal whose pre-canonical identity sorts AFTER the scalar title
    # member, while its lowercased canonical identity sorts BEFORE the scalar title member.
    scalar_member = ClaimAuthoringPayload(
        statement=AuthoringClaimStatement(
            subject=subj_addr,
            predicate=f"{KIND}.title",
            object=LiteralClaimObject(value="scalar-title-v1"),
            role="observation",
        ),
        rationale="scalar title write",
        source=source,
    )
    scalar_id = authoring_member_identity(scalar_member)
    git_oid = inst.accepted_coordinate().git_oid

    chosen_raw_tag: str | None = None
    chosen_many_member: ClaimAuthoringPayload | None = None
    chosen_canon_id: str | None = None
    for idx in range(64):
        raw_val = f"TAG_REORDER_{idx:03d}"
        cand_many = ClaimAuthoringPayload(
            statement=AuthoringClaimStatement(
                subject=subj_addr,
                predicate=canon_tag_pred,
                object=LiteralClaimObject(value=raw_val),
                role="observation",
            ),
            rationale="canonicalizing many write",
            source=source,
        )
        cand_raw_id = authoring_member_identity(cand_many)
        canon_cand = canonical_authored_claims(cand_many, lambda path: inst.blob_at(git_oid, path))
        cand_canon_id = authoring_member_identity(canon_cand)
        if cand_raw_id > scalar_id and cand_canon_id < scalar_id:
            chosen_raw_tag = raw_val
            chosen_many_member = cand_many
            chosen_canon_id = cand_canon_id
            break
    assert (
        chosen_raw_tag is not None
        and chosen_many_member is not None
        and chosen_canon_id is not None
    )

    # Pre-canonical order is [scalar_member (idx 0), chosen_many_member (idx 1)];
    # post-canonical order swaps them to [canon_many (idx 0), scalar_member (idx 1)].
    raw_many_id = authoring_member_identity(chosen_many_member)
    payload = ChangeSetAuthoringPayload(
        members=(scalar_member, chosen_many_member),
        rationale="Mixed scalar + canonicalizing many Claim",
    )
    coord = AuthoringIntentCoordinator.for_instance(inst)
    actor = AuthenticatedActor(actor_id="owner")
    created = coord.create(
        actor=actor,
        payload=payload,
        canonical_timestamp="2026-12-15T12:00:00.000000Z",
        coexisting_many_members=(raw_many_id,),
    ).intent
    assert isinstance(created.payload, ChangeSetAuthoringPayload)
    post_ids = [authoring_member_identity(m) for m in created.payload.members]
    assert post_ids == [chosen_canon_id, scalar_id]

    persisted_many = set(coord.store.coexisting_many_members(created.intent_id, actor_id="owner"))
    assert persisted_many == {chosen_canon_id}, (
        f"Expected only canonical many member {chosen_canon_id}, got {persisted_many} "
        f"(scalar_id={scalar_id})"
    )
    assert scalar_id not in persisted_many

    # Submit the intent, land a concurrent distinct `canon_tag`, and confirm activation succeeds!
    sub = coord.submit(created.intent_id, actor=actor)
    assert sub.status.proposal_id is not None
    w_conc = service_playbill_write(
        inst,
        request=WriteRequest(
            because="Concurrent distinct canon_tag add",
            changes=(AddChange(subject=wi1, field="canon_tag", value="other-tag"),),
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_conc.status == "accepted"
    act = service_activate_playbill_proposal(
        inst,
        proposal_id=sub.status.proposal_id,
        activated_by="owner",
    )
    assert act.model_dump(mode="json").get("status") == "accepted"

    # Negative check: on a fresh Subject (wi2, empty title), the scalar title member is
    # NOT marked coexisting_many, so a concurrent title write still refuses stale recompile.
    wi2 = f"{KIND}/wi-2"
    subj_addr2 = SemanticAddress.whole_artifact(f"subjects/{wi2}.json")
    second_scalar = ClaimAuthoringPayload(
        statement=AuthoringClaimStatement(
            subject=subj_addr2,
            predicate=f"{KIND}.title",
            object=LiteralClaimObject(value="scalar-title-v2"),
            role="observation",
        ),
        rationale="second scalar title write",
        source=source,
    )
    second_many = ClaimAuthoringPayload(
        statement=AuthoringClaimStatement(
            subject=subj_addr2,
            predicate=canon_tag_pred,
            object=LiteralClaimObject(value=chosen_raw_tag + "_B"),
            role="observation",
        ),
        rationale="second canonicalizing many write",
        source=source,
    )
    ordered_second = tuple(
        sorted((second_scalar, second_many), key=lambda m: authoring_member_identity(m).encode())
    )
    created2 = coord.create(
        actor=actor,
        payload=ChangeSetAuthoringPayload(
            members=ordered_second,
            rationale="Second mixed scalar + canonicalizing many Claim",
        ),
        canonical_timestamp="2026-12-15T12:01:00.000000Z",
        coexisting_many_members=(authoring_member_identity(second_many),),
    ).intent
    sub2 = coord.submit(created2.intent_id, actor=actor)
    assert sub2.status.proposal_id is not None
    w_title = service_playbill_write(
        inst,
        request=WriteRequest(
            because="Concurrent conflicting scalar title update",
            changes=(SetChange(subject=wi2, field="title", value="scalar-title-concurrent"),),
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w_title.status == "accepted"
    src2 = _proposal_result(inst, sub2.status.proposal_id)
    with pytest.raises((ProposalStale, ClientProposalStale)):
        recompile_proposal(inst, src2, preview=True)
