from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from cruxible_client.authoring.attestations import LocalEd25519ClaimAttestationSigner
from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle
from cruxible_client.contracts.authoring.models import (
    ClaimAuthoringPayload,
    ClaimDependencyDrafts,
    ExistingCaptureCitationSource,
)
from cruxible_client.contracts.captures import (
    COORDINATOR_SELF_SOURCE_CAPTURE_CONTRACT,
    build_coordinator_self_source_capture,
    build_working_selection_capture,
    builtin_contract_for_write,
    capture_contract_digest,
    capture_contract_path,
    parse_capture_envelope,
    render_capture_contract,
    render_capture_envelope,
)
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.claim_attestations import (
    ClaimAttestation,
    ClaimAttestationAppendRequest,
    ClaimAttestationCaptureReference,
    ClaimAttestationStatement,
    claim_attestation_v2_statement_bytes,
)
from cruxible_client.contracts.claims import (
    ClaimArtifact,
    ClaimRetirementAttribution,
    SubjectClaimObject,
    claim_artifact_digest,
    claim_path,
    claim_statement_digest,
    parse_claim,
)
from cruxible_client.contracts.errors import FormatError
from cruxible_client.contracts.subjects import parse_subject, subject_digest
from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
from cruxible_core.authoring.store import AuthoringIntentStore
from cruxible_core.coverage.contracts import CoverageAccessProfile
from cruxible_core.evidence.attestation_verification import _examined_capture_semantics
from cruxible_core.indexes.projection import AcceptedCoordinate
from cruxible_core.proposals.proposals import AuthenticatedActor
from cruxible_core.service.discovery.next import (
    NextRequest,
    service_playbill_next,
)
from cruxible_core.service.evidence.claim_attestations import (
    ClaimAttestationRefusal,
    service_append_claim_attestation,
)
from tests.core_support._next_support import unfolded_next
from tests.test_authoring.test_authoring_existing_capture import _activate, shared_capture_world
from tests.test_claims.test_claim_type_migrations import _accepted_claim_world

SELF_SOURCE = builtin_contract_for_write(COORDINATOR_SELF_SOURCE_CAPTURE_CONTRACT, None)

RECORDED_AT = datetime(2026, 8, 28, 15, tzinfo=UTC)


def _request(
    instance,
    owner,
    claim_id: str,
    root: Path,
    *,
    basis: str = "examined_existing",
    stance: str = "support",
    captures: tuple[str, ...] | None = None,
    attested_at: datetime = RECORDED_AT,
    valid_until: datetime | None = None,
):  # type: ignore[no-untyped-def]
    coordinate = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    tree = instance.tree_at(coordinate.git_oid)
    claim = parse_claim(tree[claim_path(claim_id)], path=claim_path(claim_id))
    subject_content = tree[claim.statement.subject.artifact_path]
    object_shell_digest = None
    if isinstance(claim.statement.object, SubjectClaimObject):
        object_path = claim.statement.object.address.artifact_path
        object_shell_digest = subject_digest(
            parse_subject(tree[object_path], path=object_path)
        ).tagged
    evidence_captures = tuple(
        sorted(
            {
                citation.capture_digest
                for citation in claim.backing.citations
                if citation.role == "evidence"
            },
            key=lambda item: item.encode("ascii"),
        )
    )
    cited = evidence_captures if captures is None else captures
    statement = ClaimAttestationStatement(
        instance_id=instance.descriptor.instance_id,
        referent_coordinate=coordinate,
        claim_identity=claim.identity,
        claim_artifact_digest=claim_artifact_digest(claim).tagged,
        claim_statement_digest=claim_statement_digest(claim.statement).tagged,
        subject_shell_digest=subject_digest(
            parse_subject(subject_content, path=claim.statement.subject.artifact_path)
        ).tagged,
        object_shell_digest=object_shell_digest,
        attesting_principal_id=owner.principal.principal_id,
        signing_key_digest=owner.principal.public_key_digest,
        attestation_basis=basis,
        stance=stance,
        cited_capture_digests=cited,
        attested_at=attested_at,
        valid_until=valid_until,
    )
    signer = LocalEd25519ClaimAttestationSigner.open(
        signer=owner.principal.principal_id,
        signing_key_id=owner.principal.public_key_digest,
        private_key_path=owner.private_key_path,
        expected_public_key=owner.principal.public_key,
        forbidden_roots=(root / "workspace", instance.root),
    )
    return ClaimAttestationAppendRequest(
        attestation=signer.sign_claim_attestation_v2(statement),
        capture_references=(
            tuple(ClaimAttestationCaptureReference(capture_digest=digest) for digest in cited)
            if basis == "new_capture"
            else ()
        ),
    )


def _resign(
    request: ClaimAttestationAppendRequest,
    owner,
    **statement_updates: object,
) -> ClaimAttestationAppendRequest:  # type: ignore[no-untyped-def]
    statement = request.attestation.statement.model_copy(update=statement_updates)
    private_key = serialization.load_ssh_private_key(
        owner.private_key_path.read_bytes(),
        password=None,
    )
    assert isinstance(private_key, Ed25519PrivateKey)
    attestation = ClaimAttestation(
        statement=statement,
        signature=private_key.sign(claim_attestation_v2_statement_bytes(statement)).hex(),
    )
    return request.model_copy(update={"attestation": attestation})


def _assert_refusal(
    instance,
    request: ClaimAttestationAppendRequest,
    code: str,
) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ClaimAttestationRefusal) as error:
        service_append_claim_attestation(
            instance,
            request=request,
            actor_id="owner",
            recorded_at=RECORDED_AT,
        )
    assert error.value.error_code == f"cruxible.claim_attestation.{code}"


def test_served_append_verifies_and_duplicate_is_an_identical_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, claim_id, owner = _accepted_claim_world(tmp_path)
    request = _request(instance, owner, claim_id, tmp_path)
    monkeypatch.setattr(
        instance, "tree_at", lambda _oid: pytest.fail("selected reads must not load the world")
    )

    first = service_append_claim_attestation(
        instance,
        request=request,
        actor_id="owner",
        recorded_at=RECORDED_AT,
    )
    retry = service_append_claim_attestation(
        instance,
        request=request.model_copy(update={"note": "ignored on duplicate"}),
        actor_id="owner",
        recorded_at=RECORDED_AT,
    )

    assert retry == first
    assert len(instance.claim_attestation_evidence_store().events()) == 1
    assert first.recorded_head == first.current_head


def test_served_append_refuses_actor_relay_before_store_disclosure(tmp_path: Path) -> None:
    instance, claim_id, owner = _accepted_claim_world(tmp_path)
    request = _request(instance, owner, claim_id, tmp_path)

    with pytest.raises(ClaimAttestationRefusal) as error:
        service_append_claim_attestation(
            instance,
            request=request,
            actor_id="reviewer",
            recorded_at=RECORDED_AT,
        )

    assert error.value.error_code == "cruxible.claim_attestation.actor_signer_mismatch"


def test_served_append_refuses_an_invalid_signature_with_exact_code(tmp_path: Path) -> None:
    instance, claim_id, owner = _accepted_claim_world(tmp_path)
    request = _request(instance, owner, claim_id, tmp_path)
    invalid = request.model_copy(
        update={"attestation": request.attestation.model_copy(update={"signature": "00" * 64})}
    )

    _assert_refusal(instance, invalid, "signature_invalid")


def test_served_append_refuses_a_terminally_retired_current_claim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance, claim_id, owner = _accepted_claim_world(tmp_path)
    request = _request(instance, owner, claim_id, tmp_path)
    from cruxible_core.evidence import attestation_verification as service_module

    accepted_claim = service_module._accepted_claim
    calls = 0

    def accepted_then_retired(tree, requested_claim_id):  # type: ignore[no-untyped-def]
        nonlocal calls
        calls += 1
        claim = accepted_claim(tree, requested_claim_id)
        if calls == 1:
            return claim
        return ClaimArtifact(
            identity=claim.identity,
            statement=claim.statement,
            backing=claim.backing,
            pins=claim.pins,
            lifecycle=ArtifactLifecycle(
                state="retired",
                predecessor_digest=claim_artifact_digest(claim).tagged,
            ),
            retirement=ClaimRetirementAttribution(reason="was-rescinded"),
        )

    monkeypatch.setattr(service_module, "_accepted_claim", accepted_then_retired)
    _assert_refusal(instance, request, "claim_terminally_retired")


def test_service_gate_independently_refuses_nonordinary_principal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance, claim_id, owner = _accepted_claim_world(tmp_path)
    request = _request(instance, owner, claim_id, tmp_path)

    class Registry:
        def require_active(self, principal_id: str):  # type: ignore[no-untyped-def]
            assert principal_id == "owner"
            return owner.principal.model_copy(update={"kind": "recovery"})

    monkeypatch.setattr(
        instance,
        "accepted_principal_registry",
        lambda *_args, **_kwargs: Registry(),
    )
    monkeypatch.setattr(
        "cruxible_core.evidence.attestation_verification.verify_claim_attestation_v2_principal",
        lambda *_args, **_kwargs: None,
    )

    _assert_refusal(instance, request, "principal_not_ordinary")


@pytest.mark.parametrize(
    ("updates", "code"),
    [
        ({"instance_id": "inst_other"}, "statement_binding_mismatch"),
        ({"claim_artifact_digest": "sha256:" + "9" * 64}, "claim_artifact_digest_mismatch"),
        ({"subject_shell_digest": "sha256:" + "8" * 64}, "statement_binding_mismatch"),
    ],
)
def test_signed_claim_bindings_refuse_cross_instance_artifact_and_shell_tampering(
    tmp_path: Path,
    updates: dict[str, object],
    code: str,
) -> None:
    instance, claim_id, owner = _accepted_claim_world(tmp_path)
    request = _resign(_request(instance, owner, claim_id, tmp_path), owner, **updates)
    _assert_refusal(instance, request, code)


def test_unaccepted_referent_and_missing_claim_refuse_exact_codes(tmp_path: Path) -> None:
    instance, claim_id, owner = _accepted_claim_world(tmp_path)
    request = _request(instance, owner, claim_id, tmp_path)
    bad_coordinate = request.attestation.statement.referent_coordinate.model_copy(
        update={"git_oid": "9" * 40}
    )
    _assert_refusal(
        instance,
        _resign(request, owner, referent_coordinate=bad_coordinate),
        "referent_coordinate_unaccepted",
    )
    _assert_refusal(
        instance,
        _resign(
            request,
            owner,
            claim_identity=request.attestation.statement.claim_identity.model_copy(
                update={"name": "CLM-ffffffffffffffffffffffffffffffff"}
            ),
        ),
        "claim_not_found_at_referent",
    )


@pytest.mark.parametrize(
    ("checked_phase", "expected_code"),
    [
        ("referent", "signing_key_invalid_at_referent"),
        ("append", "signing_key_invalid_at_append"),
    ],
)
def test_signing_key_digest_is_checked_at_each_coordinate_independently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    checked_phase: str,
    expected_code: str,
) -> None:
    instance, claim_id, owner = _accepted_claim_world(tmp_path)
    request = _resign(
        _request(instance, owner, claim_id, tmp_path),
        owner,
        signing_key_digest="sha256:" + "7" * 64,
    )
    from cruxible_core.evidence import attestation_verification as service_module

    original = service_module._verify_principal

    def phase_selective(attestation, registry, *, phase):  # type: ignore[no-untyped-def]
        if phase != checked_phase:
            return owner.principal
        return original(attestation, registry, phase=phase)

    monkeypatch.setattr(service_module, "_verify_principal", phase_selective)
    if checked_phase == "append":
        monkeypatch.setattr(
            service_module,
            "verify_claim_attestation_v2_principal",
            lambda *_args, **_kwargs: None,
        )
    _assert_refusal(instance, request, expected_code)


def test_principal_inactive_codes_are_distinct_by_coordinate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance, claim_id, owner = _accepted_claim_world(tmp_path)
    request = _request(instance, owner, claim_id, tmp_path)
    from cruxible_core.evidence import attestation_verification as service_module

    class InactiveRegistry:
        def require_active(self, _principal_id: str):  # type: ignore[no-untyped-def]
            raise FormatError("inactive")

    monkeypatch.setattr(
        instance,
        "accepted_principal_registry",
        lambda *_args, **_kwargs: InactiveRegistry(),
    )
    _assert_refusal(instance, request, "principal_inactive_at_referent")

    original = service_module._verify_principal

    def referent_allowed(attestation, registry, *, phase):  # type: ignore[no-untyped-def]
        if phase == "referent":
            return owner.principal
        return original(attestation, registry, phase=phase)

    monkeypatch.setattr(service_module, "_verify_principal", referent_allowed)
    _assert_refusal(instance, request, "principal_inactive_at_append")


def test_examined_existing_semantics_refuse_nonbacking_and_copy_only(
    tmp_path: Path,
) -> None:
    instance, claim_id, _owner = _accepted_claim_world(tmp_path)
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    claim = parse_claim(tree[claim_path(claim_id)], path=claim_path(claim_id))
    with pytest.raises(ClaimAttestationRefusal) as absent:
        _examined_capture_semantics(claim, "sha256:" + "6" * 64)
    assert absent.value.error_code.endswith("examined_capture_not_backing")

    citation = claim.backing.citations[0].model_copy(update={"role": "copy"})
    copy_only = claim.model_copy(
        update={"backing": claim.backing.model_copy(update={"citations": (citation,)})}
    )
    with pytest.raises(ClaimAttestationRefusal) as copy:
        _examined_capture_semantics(copy_only, citation.capture_digest)
    assert copy.value.error_code.endswith("examined_capture_not_evidence")


def _coordinator_new_capture(instance, claim_id: str):  # type: ignore[no-untyped-def]
    return build_coordinator_self_source_capture(
        store=instance.body_store(),
        accepted_contract=SELF_SOURCE,
        actor_id="owner",
        claim_id=claim_id,
        body=b"new exact Claim-bound observation\n",
        observed_at=RECORDED_AT,
        accepted_coordinate=AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
    )


def _store_envelope(instance, envelope):  # type: ignore[no-untyped-def]
    return instance.body_store().store(render_capture_envelope(envelope)).digest


def test_new_capture_account_commits_only_server_evaluated_admissions(tmp_path: Path) -> None:
    instance, claim_id, owner = _accepted_claim_world(tmp_path)
    capture = _coordinator_new_capture(instance, claim_id)
    service_append_claim_attestation(
        instance,
        request=_request(
            instance,
            owner,
            claim_id,
            tmp_path,
            basis="new_capture",
            captures=(capture.capture_digest,),
        ),
        actor_id="owner",
        recorded_at=RECORDED_AT,
    )
    account = instance.claim_attestation_evidence_store().events()[0][1].verification_account
    assert account.admitted_capture_digests == ()
    assert account.statement.cited_capture_digests == (capture.capture_digest,)


def test_new_capture_refuses_unavailable_invalid_and_unresolved_contract(
    tmp_path: Path,
) -> None:
    instance, claim_id, owner = _accepted_claim_world(tmp_path)
    missing = "sha256:" + "6" * 64
    _assert_refusal(
        instance,
        _request(
            instance,
            owner,
            claim_id,
            tmp_path,
            basis="new_capture",
            captures=(missing,),
        ),
        "capture_unavailable",
    )
    malformed = instance.body_store().store(b"not a Capture envelope").digest
    _assert_refusal(
        instance,
        _request(
            instance,
            owner,
            claim_id,
            tmp_path,
            basis="new_capture",
            captures=(malformed,),
        ),
        "capture_invalid",
    )

    direct = _coordinator_new_capture(instance, claim_id)
    envelope = parse_capture_envelope(
        instance.body_store().read(
            direct.capture_digest,
            access=BodyAccessContext(principal_id="test", can_read_body=True),
        )
    )
    unresolved = _store_envelope(
        instance,
        envelope.model_copy(update={"capture_contract_digest": "sha256:" + "5" * 64}),
    )
    _assert_refusal(
        instance,
        _request(
            instance,
            owner,
            claim_id,
            tmp_path,
            basis="new_capture",
            captures=(unresolved,),
        ),
        "capture_contract_unresolved",
    )


def test_new_capture_refuses_provider_executable_binding_and_admission_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance, claim_id, owner = _accepted_claim_world(tmp_path)
    direct = _coordinator_new_capture(instance, claim_id)
    envelope = parse_capture_envelope(
        instance.body_store().read(
            direct.capture_digest,
            access=BodyAccessContext(principal_id="test", can_read_body=True),
        )
    )
    variants = (
        (
            envelope.model_copy(
                update={"producer": ArtifactIdentity(kind="Provider", name="missing-provider")}
            ),
            "capture_provider_unresolved",
        ),
        (
            envelope.model_copy(
                update={
                    "run_coordinate": envelope.run_coordinate.model_copy(
                        update={
                            "executable_identity": ArtifactIdentity(
                                kind="Provider", name="missing-executable"
                            )
                        }
                    )
                }
            ),
            "capture_executable_unresolved",
        ),
        (
            envelope.model_copy(
                update={
                    "commitment": envelope.commitment.model_copy(
                        update={"byte_length": envelope.commitment.byte_length + 1}
                    )
                }
            ),
            "capture_binding_invalid",
        ),
    )
    for variant, code in variants:
        digest = _store_envelope(instance, variant)
        _assert_refusal(
            instance,
            _request(
                instance,
                owner,
                claim_id,
                tmp_path,
                basis="new_capture",
                captures=(digest,),
            ),
            code,
        )

    monkeypatch.setattr(
        "cruxible_core.evidence.attestation_verification.evaluate_capture_evidence_admissions",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ValueError("unreproducible policy")),
    )
    _assert_refusal(
        instance,
        _request(
            instance,
            owner,
            claim_id,
            tmp_path,
            basis="new_capture",
            captures=(direct.capture_digest,),
        ),
        "capture_admission_refused",
    )


def test_new_capture_refuses_contract_not_live_at_referent(tmp_path: Path) -> None:
    instance, claim_id, owner = _accepted_claim_world(tmp_path)
    direct = _coordinator_new_capture(instance, claim_id)
    envelope = parse_capture_envelope(
        instance.body_store().read(
            direct.capture_digest,
            access=BodyAccessContext(principal_id="test", can_read_body=True),
        )
    )
    old_digest = capture_contract_digest(SELF_SOURCE).tagged
    retired = SELF_SOURCE.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired",
                predecessor_digest=old_digest,
            )
        }
    )
    retired_digest = capture_contract_digest(retired).tagged
    retired_envelope = envelope.model_copy(
        update={
            "capture_contract_digest": retired_digest,
            "run_coordinate": envelope.run_coordinate.model_copy(
                update={"executable_digest": retired_digest}
            ),
        }
    )
    retired_capture = _store_envelope(instance, retired_envelope)
    request = _request(
        instance,
        owner,
        claim_id,
        tmp_path,
        basis="new_capture",
        captures=(retired_capture,),
    )
    signed_coordinate = request.attestation.statement.referent_coordinate
    referent = instance.resolve_accepted_coordinate(
        git_oid=signed_coordinate.git_oid,
        semantic_root=signed_coordinate.semantic_root,
        generation_root=signed_coordinate.generation_root,
        compiler_digest=signed_coordinate.compiler_digest,
    )
    referent_tree = instance.tree_at(referent.git_oid)
    referent_tree[capture_contract_path(retired.identity.name)] = render_capture_contract(retired)
    claim = parse_claim(referent_tree[claim_path(claim_id)], path=claim_path(claim_id))
    from cruxible_core.evidence.attestation_verification import _new_capture_accounts
    from cruxible_core.service.claims.claims import _claim_law_evidence

    with pytest.raises(ClaimAttestationRefusal) as error:
        _new_capture_accounts(
            bodies=instance.body_store(),
            principals=instance.accepted_principal_registry(referent),
            law=_claim_law_evidence(instance, path=claim_path(claim_id), at=referent),
            producer_receipt_resolver=None,
            statement=request.attestation.statement,
            claim=claim,
            referent_tree=referent_tree,
            append_tree=referent_tree,
        )
    assert error.value.error_code.endswith("capture_contract_not_live_at_referent")


def test_next_reads_one_exact_evidence_head(
    tmp_path: Path,
) -> None:
    instance, claim_id, owner = _accepted_claim_world(tmp_path)
    coordinate = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    capture = build_coordinator_self_source_capture(
        store=instance.body_store(),
        accepted_contract=SELF_SOURCE,
        actor_id="owner",
        claim_id=claim_id,
        body=b"new supporting observation\n",
        observed_at=RECORDED_AT,
        accepted_coordinate=coordinate,
    )
    request = _request(
        instance,
        owner,
        claim_id,
        tmp_path,
        basis="new_capture",
        captures=(capture.capture_digest,),
    )
    appended = service_append_claim_attestation(
        instance,
        request=request,
        actor_id="owner",
        recorded_at=RECORDED_AT,
    )
    access = CoverageAccessProfile(
        profile_id="attestation-door-test",
        permitted_access_classes=("instance", "public"),
    )

    result = unfolded_next(
        instance,
        request=NextRequest(
            evaluation_time=RECORDED_AT,
            full_ids=True,
            access_profile=access,
            at_attestation_head_digest=appended.current_head,
        ),
    )

    assert result.tag == "playbill-next-result-v2"
    assert result.attestation_head_digest == appended.current_head
    assert result == unfolded_next(
        instance,
        request=NextRequest(
            evaluation_time=RECORDED_AT,
            full_ids=True,
            access_profile=access,
            at_attestation_head_digest=appended.current_head,
        ),
    )
    # Without a pinned head the queue reads the current one: the same answer here.
    assert (
        unfolded_next(
            instance,
            request=NextRequest(evaluation_time=RECORDED_AT, full_ids=True, access_profile=access),
        )
        == result
    )
    rows = tuple(item for item in result.items if item.reason == "claim_new_evidence_supporting")
    assert len(rows) == 1
    assert set(rows[0].detail) == {
        "claim_id",
        "claim_artifact_digest",
        "capture_digest",
        "attestation_event_digest",
        "attestation_envelope_digest",
        "attestation_basis",
        "stance",
        "attesting_principal",
        "attested_at",
        "current_at_append",
        "lineage_status",
    }
    assert rows[0].detail["lineage_status"] == "proven"
    # The door example revises the Claim citing the Capture: the set verb, on
    # every profile, with the Capture as evidence.
    assert rows[0].repair.operation == "cruxible.set"
    assert rows[0].repair.arguments["claim_id"] == claim_id
    # A write repair also asks for its reason: the caller fills `--because`.
    assert f" --capture {capture.capture_digest} " in rows[0].repair.command
    assert rows[0].repair.command.endswith(" --because '<TEXT>'")
    assert rows[0].repair.operands_to_add == ("because",)


def _assert_successor_resolves_attestation_membership(
    tmp_path: Path,
    *,
    stance: str,
    reason: str,
) -> None:
    (
        instance,
        owner,
        _actor,
        _first_claim_id,
        claim_id,
        _coordinator,
        shared_payload,
    ) = shared_capture_world(tmp_path)
    coordinate = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    selected = b"new evidence for the accepted claim"
    source = instance.body_store().store(selected)
    capture = build_working_selection_capture(
        store=instance.body_store(),
        actor_id="owner",
        claim_id=claim_id,
        rationale="A new independent source observation awaits adjudication.",
        observed_at=RECORDED_AT,
        accepted_coordinate=coordinate,
        source_id="repo.work-items",
        coordinate={
            "source_byte_length": len(selected),
            "source_content_digest": source.digest,
        },
        selector={"anchor": "new evidence", "start_byte": 0, "end_byte": len(selected)},
        selected_content=selected,
    )
    request = _request(
        instance,
        owner,
        claim_id,
        tmp_path,
        basis="new_capture",
        stance=stance,
        captures=(capture.capture_digest,),
    )
    service_append_claim_attestation(
        instance,
        request=request,
        actor_id="owner",
        recorded_at=RECORDED_AT,
    )
    access = CoverageAccessProfile(
        profile_id="attestation-door-resolution",
        permitted_access_classes=("instance", "public"),
    )

    def rows() -> tuple:  # type: ignore[no-untyped-def]
        return tuple(
            item
            for item in unfolded_next(
                instance,
                request=NextRequest(
                    evaluation_time=RECORDED_AT,
                    access_profile=access,
                ),
            ).items
            if item.reason == reason
        )

    def cite(role: str, timestamp: str) -> None:
        coordinator = AuthoringIntentCoordinator(
            instance=instance,
            store=AuthoringIntentStore(instance.root / instance.descriptor.storage.exhaust),
        )
        payload = ClaimAuthoringPayload(
            statement=shared_payload.statement,
            rationale="Adjudicate the newly observed Capture through the shipped citation path.",
            source=ExistingCaptureCitationSource(capture_digest=capture.capture_digest),
            citation_role=role,  # type: ignore[arg-type]
            revises=claim_id,
            dependency_drafts=ClaimDependencyDrafts(),
        )
        actor = AuthenticatedActor(actor_id="owner")
        intent = coordinator.create(
            actor=actor,
            payload=payload,
            canonical_timestamp=timestamp,
        ).intent
        submitted = coordinator.submit(intent.intent_id, actor=actor)
        assert submitted.status.proposal_id is not None, (
            None
            if submitted.intent.last_preflight is None
            else submitted.intent.last_preflight.frontier.diagnostics
        )
        _activate(instance, submitted)
        instance.refresh()

    assert len(rows()) == 1
    # This ClaimType's rule names the Capture's contract, so the verdict reads a
    # copy of it as evidence (one eligibility gate): the copy successor admits
    # it, and nothing is left to adjudicate.
    cite("copy", "2026-08-28T15:01:00.000000Z")
    from cruxible_core.service.claims.claims import service_get_playbill_claim

    accounts = service_get_playbill_claim(instance, identity=claim_id).admission_accounts
    assert [
        (item.citation_role, item.status)
        for item in accounts
        if item.capture_digest == capture.capture_digest
    ] == [("copy", "admitted")]
    assert rows() == ()
    cite("evidence", "2026-08-28T15:02:00.000000Z")
    assert rows() == ()


def test_copy_successor_the_rule_admits_resolves_membership_as_evidence_does(
    tmp_path: Path,
) -> None:
    _assert_successor_resolves_attestation_membership(
        tmp_path,
        stance="contradict",
        reason="claim_contradicting_evidence_available",
    )


def test_new_evidence_rows_count_only_attestations_current_at_the_evaluation_time(
    tmp_path: Path,
) -> None:
    from datetime import timedelta

    instance, claim_id, owner = _accepted_claim_world(tmp_path)
    coordinate = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    capture = build_coordinator_self_source_capture(
        store=instance.body_store(),
        accepted_contract=SELF_SOURCE,
        actor_id="owner",
        claim_id=claim_id,
        body=b"contradicting observation\n",
        observed_at=RECORDED_AT,
        accepted_coordinate=coordinate,
    )
    appended = service_append_claim_attestation(
        instance,
        request=_request(
            instance,
            owner,
            claim_id,
            tmp_path,
            basis="new_capture",
            stance="contradict",
            captures=(capture.capture_digest,),
            valid_until=RECORDED_AT + timedelta(hours=1),
        ),
        actor_id="owner",
        recorded_at=RECORDED_AT,
    )
    access = CoverageAccessProfile(
        profile_id="attestation-door-test",
        permitted_access_classes=("instance", "public"),
    )

    def rows(at: datetime) -> tuple:  # type: ignore[type-arg]
        result = service_playbill_next(
            instance,
            request=NextRequest(
                evaluation_time=at,
                access_profile=access,
                at_attestation_head_digest=appended.current_head,
            ),
        )
        return tuple(
            item for item in result.items if item.reason == "claim_contradicting_evidence_available"
        )

    assert len(rows(RECORDED_AT)) == 1
    # Not yet attested, and past valid_until: neither asks for adjudication.
    assert rows(RECORDED_AT - timedelta(minutes=1)) == ()
    assert rows(RECORDED_AT + timedelta(hours=2)) == ()


def test_get_evidence_and_why_list_this_versions_recorded_attestations_and_whether_they_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_client.contracts.get_reads import GetRequest
    from cruxible_core.service.claims.claims import service_explain_playbill_claim
    from cruxible_core.service.discovery.get import service_playbill_get

    instance, claim_id, owner = _accepted_claim_world(tmp_path)
    contradict = _request(instance, owner, claim_id, tmp_path, stance="contradict")
    recorded = service_append_claim_attestation(
        instance, request=contradict, actor_id="owner", recorded_at=RECORDED_AT
    )
    store = instance.claim_attestation_evidence_store()
    partitions: list[str | None] = []
    events = store.events

    def partition_read(**kwargs):  # type: ignore[no-untyped-def]
        partitions.append(kwargs.get("partition_digest"))
        return events(**kwargs)

    monkeypatch.setattr(store, "events", partition_read)
    evaluation_time = RECORDED_AT + timedelta(minutes=1)
    access = BodyAccessContext(principal_id="owner", can_read_body=False)

    def evidence():  # type: ignore[no-untyped-def]
        result = service_playbill_get(
            instance,
            request=GetRequest(
                ref=f"Claim:{claim_id}", detail="evidence", evaluation_time=evaluation_time
            ),
            access=access,
        )
        assert result.evidence is not None
        return result.evidence.attestations

    (shown,) = evidence()
    cited = contradict.attestation.statement.cited_capture_digests
    assert (shown.record, shown.stance, shown.principal) == ("event", "contradict", "owner")
    assert shown.event == recorded.event_digest
    assert shown.current is True
    # Recorded, not accepted: the verdict never reads it, and no policy names it.
    assert shown.counts is False
    assert shown.counts_reason == ("not_accepted" if cited else "cites_no_capture")
    # One read of this Claim version's own partition, never the whole door.
    assert partitions and all(item == recorded.partition_digest for item in partitions)

    support = _request(
        instance,
        owner,
        claim_id,
        tmp_path,
        stance="support",
        attested_at=RECORDED_AT + timedelta(seconds=1),
    )
    service_append_claim_attestation(
        instance,
        request=support,
        actor_id="owner",
        recorded_at=RECORDED_AT + timedelta(seconds=1),
    )
    superseded, latest = evidence()
    assert (superseded.stance, superseded.current, superseded.counts_reason) == (
        "contradict",
        False,
        "not_current",
    )
    assert (latest.stance, latest.current) == ("support", True)

    why = service_explain_playbill_claim(
        instance, identity=f"Claim:{claim_id}", evaluation_time=evaluation_time
    )
    assert [(item.record, item.stance, item.counts) for item in why.attestation_accounts] == [
        ("event", "contradict", False),
        ("event", "support", False),
    ]


def test_a_current_contradiction_with_no_policy_is_resurfaced_neutrally_in_next(
    tmp_path: Path,
) -> None:
    """Core resurfaces, agents judge: one row per principal's standing contradiction.

    The ClaimType has no consequence policy, so the verdict does not move; the
    row reuses the contradicting-evidence adjudication and leaves with the word.
    """

    from cruxible_core.service.evidence.evidence import service_evaluate_playbill_claim_verdict

    instance, claim_id, owner = _accepted_claim_world(tmp_path)
    access = CoverageAccessProfile(
        profile_id="attestation-door-test",
        permitted_access_classes=("instance", "public"),
    )
    evaluation_time = RECORDED_AT + timedelta(minutes=5)

    def verdict():  # type: ignore[no-untyped-def]
        return service_evaluate_playbill_claim_verdict(
            instance, claim_identity=f"Claim:{claim_id}", evaluation_time=evaluation_time
        ).verdict

    def rows(at: datetime = evaluation_time) -> tuple:  # type: ignore[type-arg]
        result = unfolded_next(
            instance,
            request=NextRequest(evaluation_time=at, full_ids=True, access_profile=access),
        )
        return tuple(
            item for item in result.items if item.reason == "claim_contradicting_evidence_available"
        )

    before = verdict()
    assert rows() == ()
    contradict = _request(
        instance,
        owner,
        claim_id,
        tmp_path,
        stance="contradict",
        valid_until=RECORDED_AT + timedelta(hours=1),
    )
    recorded = service_append_claim_attestation(
        instance, request=contradict, actor_id="owner", recorded_at=RECORDED_AT
    )

    (row,) = rows()
    assert row.subject_identity == f"Claim:{claim_id}"
    assert row.related_identities == ("Principal:owner",)
    assert row.detail["attestation_basis"] == "examined_existing"
    assert row.detail["attestation_event_digest"] == recorded.event_digest
    assert row.repair is not None
    assert row.repair.required_change == "adjudicate_contradicting_evidence"
    assert verdict() == before
    # Not yet attested, and past valid_until: nothing asks for adjudication.
    assert rows(RECORDED_AT - timedelta(minutes=1)) == ()
    assert rows(RECORDED_AT + timedelta(hours=2)) == ()

    # The same principal's later word stands instead: the row leaves with it.
    service_append_claim_attestation(
        instance,
        request=_request(
            instance,
            owner,
            claim_id,
            tmp_path,
            stance="support",
            attested_at=RECORDED_AT + timedelta(minutes=1),
        ),
        actor_id="owner",
        recorded_at=RECORDED_AT + timedelta(minutes=1),
    )
    assert rows() == ()


@pytest.mark.parametrize(
    ("stance", "reason"),
    [
        ("contradict", "claim_contradicting_evidence_available"),
        ("unsure", "claim_new_evidence_unreviewed"),
        ("support", "claim_new_evidence_supporting"),
    ],
)
def test_incremental_next_door_parity_across_attachment_citation_and_replace(
    tmp_path: Path, stance: str, reason: str
) -> None:
    """Incremental next worker matches unfolded_next across attachment add and replace."""
    from cruxible_client.contracts.artifacts import ArtifactLifecycle
    from cruxible_client.contracts.claim_types import (
        claim_type_digest,
        claim_type_path,
        parse_claim_type,
        render_claim_type,
    )
    from cruxible_client.contracts.claims import LiteralClaimObject, claim_path
    from cruxible_core.consumers.next import facts as next_facts
    from cruxible_core.proposals.proposals import ProposalAdmissionRequest
    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
    from cruxible_core.service.evidence.attachments import active_claim_evidence_attachments

    (
        instance,
        owner,
        _actor,
        _first_claim_id,
        claim_id,
        _coordinator,
        shared_payload,
    ) = shared_capture_world(tmp_path)
    coordinate = AcceptedCoordinate.from_internal(instance.accepted_coordinate())

    def make_capture(payload_bytes: bytes, anchor: str):
        source = instance.body_store().store(payload_bytes)
        return build_working_selection_capture(
            store=instance.body_store(),
            actor_id="owner",
            claim_id=claim_id,
            rationale="Independent source observation for door parity verification.",
            observed_at=RECORDED_AT,
            accepted_coordinate=coordinate,
            source_id="repo.work-items",
            coordinate={
                "source_byte_length": len(payload_bytes),
                "source_content_digest": source.digest,
            },
            selector={"anchor": anchor, "start_byte": 0, "end_byte": len(payload_bytes)},
            selected_content=payload_bytes,
        )

    cap_attested = make_capture(b"new attested evidence for door parity", "new attested")
    cap_replacement = make_capture(b"replacement evidence after value change", "replacement")

    service_append_claim_attestation(
        instance,
        request=_request(
            instance,
            owner,
            claim_id,
            tmp_path,
            basis="new_capture",
            stance=stance,
            captures=(cap_attested.capture_digest,),
        ),
        actor_id="owner",
        recorded_at=RECORDED_AT,
    )
    access = CoverageAccessProfile(
        profile_id="attestation-door-incremental-parity",
        permitted_access_classes=("instance", "public"),
    )

    def assert_parity(*, initialized: bool = True) -> tuple:  # type: ignore[type-arg]
        from unittest import mock

        from cruxible_core.service.discovery import next as next_module

        req = NextRequest(evaluation_time=RECORDED_AT, access_profile=access)
        if initialized:
            with mock.patch.object(
                next_module, "_oracle_claim_rows", side_effect=AssertionError("folded")
            ):
                in_memory = unfolded_next(instance, request=req)
        else:
            in_memory = None
        next_facts.catch_up(instance, now=RECORDED_AT)
        with mock.patch.object(
            next_module, "_oracle_claim_rows", side_effect=AssertionError("folded")
        ):
            persisted = unfolded_next(instance, request=req)
        with mock.patch.object(next_facts, "served_claim_rows", return_value=None):
            cold = unfolded_next(instance, request=req)
        persisted_dump = [item.model_dump(mode="json") for item in persisted.items]
        cold_dump = [item.model_dump(mode="json") for item in cold.items]
        if in_memory is not None:
            in_mem_dump = [item.model_dump(mode="json") for item in in_memory.items]
            assert in_mem_dump == cold_dump
        assert persisted_dump == cold_dump
        return tuple(item for item in persisted.items if item.reason == reason)

    def submit_claim_authoring(
        *,
        capture_digest: str,
        role: str,
        timestamp: str,
        statement: object = None,
    ) -> None:
        coordinator = AuthoringIntentCoordinator(
            instance=instance,
            store=AuthoringIntentStore(instance.root / instance.descriptor.storage.exhaust),
        )
        payload = ClaimAuthoringPayload(
            statement=shared_payload.statement if statement is None else statement,  # type: ignore[arg-type]
            rationale="Adjudicate via citation.",
            source=ExistingCaptureCitationSource(capture_digest=capture_digest),
            citation_role=role,  # type: ignore[arg-type]
            revises=claim_id,
            dependency_drafts=ClaimDependencyDrafts(),
        )
        actor = AuthenticatedActor(actor_id="owner")
        intent = coordinator.create(
            actor=actor, payload=payload, canonical_timestamp=timestamp
        ).intent
        submitted = coordinator.submit(intent.intent_id, actor=actor)
        assert submitted.status.proposal_id is not None, (
            None
            if submitted.intent.last_preflight is None
            else submitted.intent.last_preflight.frontier.diagnostics
        )
        _activate(instance, submitted)
        instance.refresh()

    # (a) Before attachment citation: door row present in both cold and incremental next.
    assert len(assert_parity(initialized=False)) == 1

    # (b) After cite("copy") via ClaimEvidenceAttachment: Claim blob unchanged, row resolved.
    claim_before_blob = instance.blob_at(
        instance.accepted_coordinate().git_oid, claim_path(claim_id)
    )
    submit_claim_authoring(
        capture_digest=cap_attested.capture_digest,
        role="copy",
        timestamp="2026-08-28T15:01:00.000000Z",
    )
    head_after_copy = instance.accepted_coordinate()
    assert instance.blob_at(head_after_copy.git_oid, claim_path(claim_id)) == claim_before_blob
    assert len(active_claim_evidence_attachments(instance, head_after_copy, claim_id)) == 1
    assert assert_parity() == ()

    # (c) After cite("evidence") via ClaimEvidenceAttachment: still resolved, cold == incremental.
    submit_claim_authoring(
        capture_digest=cap_attested.capture_digest,
        role="evidence",
        timestamp="2026-08-28T15:02:00.000000Z",
    )
    head_after_ev = instance.accepted_coordinate()
    assert instance.blob_at(head_after_ev.git_oid, claim_path(claim_id)) == claim_before_blob
    assert len(active_claim_evidence_attachments(instance, head_after_ev, claim_id)) == 2
    assert assert_parity() == ()

    # (d) After switching ClaimType to revision_evidence="replace" (mechanical rederivation
    #     carries active attachments -> still resolved!) and revising the value under replace
    #     (retiring prior attachments and citing a different capture): active attachments
    #     drop to (), and incremental next matches cold unfolded_next identically.
    from cruxible_core.claims.claim_type_migrations import (
        ClaimTypeDependentDisposition,
        build_dependent_closure_candidate,
        dependent_closure_inventory,
    )

    ct_path = claim_type_path(shared_payload.statement.predicate)
    head_ct = instance.accepted_coordinate()
    tree = dict(instance.tree_at(head_ct.git_oid))
    ct_current = parse_claim_type(tree[ct_path], path=ct_path)
    if ct_current.revision_evidence != "replace":
        ct_replace = ct_current.model_copy(
            update={
                "revision_evidence": "replace",
                "lifecycle": ArtifactLifecycle(
                    state="live", predecessor_digest=claim_type_digest(ct_current).tagged
                ),
            }
        )
        changed_ct = {ct_path: render_claim_type(ct_replace)}
        inventory = dependent_closure_inventory(
            tree, roots=(ct_replace.identity,), fixed_paths=frozenset(changed_ct)
        )
        settled_ct, _ = build_dependent_closure_candidate(
            tree=tree,
            changed=changed_ct,
            inventory=inventory,
            dispositions=tuple(
                ClaimTypeDependentDisposition(identity=item.identity, disposition="successor")
                for item in inventory
            ),
        )
        sub_ct = instance.proposal_service().submit(
            actor=AuthenticatedActor(actor_id="owner"),
            request=ProposalAdmissionRequest(
                target_ref="refs/proposals/owner/set-replace-mode",
                proposed_base_oid=head_ct.git_oid,
            ),
            candidate_tree={**tree, **settled_ct, **changed_ct},
            timestamp="2026-08-28T15:02:30.000000Z",
        )
        assert sub_ct.candidate is not None, sub_ct.evaluation
        service_activate_playbill_proposal(
            instance, proposal_id=sub_ct.admission.proposal_id, activated_by="owner"
        )
        instance.refresh()
        ct_current = ct_replace
        # Mechanical ClaimType rederivation carried the live attachments -> still resolved!
        head_rederived = instance.accepted_coordinate()
        assert len(active_claim_evidence_attachments(instance, head_rederived, claim_id)) == 2
        assert assert_parity() == ()

    replaced_statement = shared_payload.statement.model_copy(
        update={
            "claim_type_digest": claim_type_digest(ct_current).tagged,
            "object": LiteralClaimObject(value="blocked"),
        }
    )
    submit_claim_authoring(
        capture_digest=cap_replacement.capture_digest,
        role="evidence",
        timestamp="2026-08-28T15:03:00.000000Z",
        statement=replaced_statement,
    )
    head_after_replace = instance.accepted_coordinate()
    assert active_claim_evidence_attachments(instance, head_after_replace, claim_id) == ()
    assert len(assert_parity()) == 1
