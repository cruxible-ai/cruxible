"""The one ClaimType canonical model: wire, digest, law and authoring profiles."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from cruxible_client.contracts.artifacts import (
    ArtifactIdentity,
    ArtifactLifecycle,
)
from cruxible_client.contracts.authoring_profiles import (
    CLAIM_TYPE_AUTHORING_PROFILES,
    AuthoringProfileError,
    ClaimTypeProfileInput,
    expand_claim_type_profile,
    verify_claim_type_expansion_evidence,
)
from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.claim_types import (
    AcceptedClaimType,
    ClaimAttestationConsequencePolicy,
    ClaimAttestationConsequenceRule,
    ClaimEvidenceFreshness,
    ClaimFreshnessDuration,
    ClaimPrecedence,
    ClaimType,
    ClaimTypeFormatError,
    ClaimTypeFreshnessHorizonInvalid,
    claim_type_digest,
    claim_type_path,
    evaluate_claim_type_law,
    parse_claim_type,
    render_claim_type,
)
from cruxible_client.contracts.policies import (
    ClaimEvidenceAdmissionPolicy,
)
from cruxible_core.compiler.compiler import current_compiler_coordinate
from cruxible_core.proposals.proposals import AuthenticatedActor, ProposalAdmissionRequest
from cruxible_core.service.proposals.review import service_review_playbill_proposal
from cruxible_core.storage.cas import BodyAccessContext
from tests.core_support._support import initialize_local
from tests.support.claim_types import claim_type as build_claim_type
from tests.support.claim_types import claim_type_changes


def literal_claim_type() -> ClaimType:
    return build_claim_type(
        predicate="project.work_item.status",
        value_type={
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "enum": ["blocked", "done", "ready"],
            "type": "string",
        },
    )


def test_claim_type_parse_render_digest_and_path_match_the_golden() -> None:
    fixture_path = Path(__file__).parents[1] / "goldens" / "playbill" / "claim-type-v1.json"
    fixture = json.loads(fixture_path.read_bytes())
    claim_type = ClaimType.model_validate(fixture["claim_type"])
    # The frozen historical golden explicitly carries the pre-0.7.2 precedence list;
    # parsing and re-rendering it must preserve both its wire bytes and digest.
    historical_golden = literal_claim_type().model_copy(
        update={
            "precedence": ClaimPrecedence(
                roles=("normative", "environment_binding", "observation", "derivation"),
                revisable_by_procedures=("environment_binding", "observation", "derivation"),
            )
        }
    )

    assert claim_type == historical_golden
    assert claim_type_path(claim_type.predicate) == "claim-types/project.work_item/status.json"
    rendered = render_claim_type(claim_type)
    assert rendered.decode() == fixture["canonical_wire"]
    assert claim_type_digest(claim_type).tagged == fixture["artifact_digest"]
    assert (
        parse_claim_type(
            rendered,
            path="claim-types/project.work_item/status.json",
        )
        == claim_type
    )


def test_claim_type_combines_structure_and_all_three_policy_surfaces() -> None:
    claim_type = literal_claim_type()
    assert claim_type.structure.predicate == claim_type.predicate
    assert claim_type.evidence_admission_policy.tag == (
        "cruxible-claim-evidence-admission-policy-v4"
    )
    assert claim_type.admission_policy.tag == "playbill-claim-admission-policy-v1"
    assert claim_type.resolution_policy.tag == "playbill-claim-resolution-policy-v1"
    assert not hasattr(claim_type.admission_policy, "backing_requirements")


def test_claim_type_refuses_identity_path_cardinality_and_policy_tag_drift() -> None:
    claim_type = literal_claim_type()
    with pytest.raises(ValidationError, match="identity"):
        claim_type.model_copy(
            update={"identity": ArtifactIdentity(kind="ClaimType", name="project.other")}
        ).__class__.model_validate(
            {
                **claim_type.model_dump(mode="json"),
                "identity": {"kind": "ClaimType", "name": "project.other"},
            }
        )
    with pytest.raises(ValidationError, match="cardinality"):
        ClaimType.model_validate(
            {
                **claim_type.model_dump(mode="json"),
                "resolution_policy": {
                    **claim_type.resolution_policy.model_dump(mode="json"),
                    "cardinality": "many",
                    "selector": "all",
                },
            }
        )
    with pytest.raises(ClaimTypeFormatError, match="identity/path"):
        parse_claim_type(render_claim_type(claim_type), path="claim-types/project/other.json")
    payload = claim_type.model_dump(mode="json")
    payload["evidence_admission_policy"]["tag"] = "unknown"
    with pytest.raises(ValidationError):
        ClaimType.model_validate(payload)


def test_claim_type_successor_requires_exact_predecessor_digest_shape() -> None:
    claim_type = literal_claim_type()
    successor = claim_type.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(claim_type).tagged)
        }
    )
    assert successor.lifecycle.predecessor_digest == claim_type_digest(claim_type).tagged


def test_claim_type_succession_has_no_artifact_role_plane() -> None:
    original = literal_claim_type()
    predecessor = AcceptedClaimType(
        path=claim_type_path(original.predicate),
        claim_type=original,
        artifact_digest=claim_type_digest(original).tagged,
    )
    widened = original.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(original).tagged),
        }
    )

    accepted = evaluate_claim_type_law(
        widened,
        path=predecessor.path,
        predecessor=predecessor,
    )
    assert accepted.verdict == "accepted"
    assert accepted.approval_scope == ()

    narrowed = original.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(widened).tagged)
        }
    )
    narrowed_result = evaluate_claim_type_law(
        narrowed,
        path=predecessor.path,
        predecessor=AcceptedClaimType(
            path=predecessor.path,
            claim_type=widened,
            artifact_digest=claim_type_digest(widened).tagged,
        ),
    )
    assert narrowed_result.verdict == "accepted"

    payload = original.model_dump(mode="json")
    payload["authority"] = {"propose_roles": ["owner"], "approve_roles": ["owner"]}
    with pytest.raises(ValidationError, match="authority"):
        ClaimType.model_validate(payload)
    assert narrowed_result.approval_scope == ()


def test_a_freshness_horizon_is_an_optional_positive_digested_member() -> None:
    original = literal_claim_type()
    successor = ClaimType.model_validate(
        {
            **original.model_dump(mode="json"),
            "evidence_freshness": ClaimEvidenceFreshness(
                stale_after=ClaimFreshnessDuration(microseconds=30_000_000)
            ).model_dump(mode="json"),
            "lifecycle": ArtifactLifecycle(
                predecessor_digest=claim_type_digest(original).tagged
            ).model_dump(mode="json"),
        }
    )

    rendered = render_claim_type(successor)
    assert parse_claim_type(rendered, path=claim_type_path(successor.predicate)) == successor
    assert claim_type_digest(successor).tagged != claim_type_digest(original).tagged
    assert successor.structure == original.structure
    assert render_claim_type(original) == render_claim_type(literal_claim_type())


def test_the_one_format_pins_its_exact_wire_and_digest() -> None:
    # Frozen historical precedence wire/digest remains byte- and digest-identical.
    original = literal_claim_type().model_copy(
        update={
            "precedence": ClaimPrecedence(
                roles=("normative", "environment_binding", "observation", "derivation"),
                revisable_by_procedures=("environment_binding", "observation", "derivation"),
            )
        }
    )
    successor = ClaimType.model_validate(
        {
            **original.model_dump(mode="json"),
            "evidence_freshness": ClaimEvidenceFreshness(
                stale_after=ClaimFreshnessDuration(microseconds=30_000_000)
            ).model_dump(mode="json"),
        }
    )

    assert hashlib.sha256(render_claim_type(original)).hexdigest() == (
        "65fa7fb2dde28ff5c74d0e28f1ea11cf3a5c685992449b7bf548ad5952802aa1"
    )
    assert claim_type_digest(original).tagged == (
        "sha256:086d30be223b0a7fbfd9f7af075bfa7cfe14a066afd0be7c47451843f8f7e566"
    )
    assert hashlib.sha256(render_claim_type(successor)).hexdigest() == (
        "0687b8d9a25e8df589ccf67df0c5565692f5014d7f3d3bc6addcf2c734954453"
    )
    assert claim_type_digest(successor).tagged == (
        "sha256:770c549c4db2670164fa4ebc8e732a7a62ea685f1df91239c0d2f0b945c54c1a"
    )
    # 0.7.2 historical precedence (dd-roles-and-mandates-over-normative-gate) stays bit-identical.
    historical_072 = literal_claim_type().model_copy(
        update={
            "precedence": ClaimPrecedence(
                roles=("normative", "environment_binding", "observation", "derivation"),
                revisable_by_procedures=(
                    "normative",
                    "environment_binding",
                    "observation",
                    "derivation",
                ),
            )
        }
    )
    assert hashlib.sha256(render_claim_type(historical_072)).hexdigest() == (
        "1f2ec429742a96277edbb62f0550876c1680d5f8591f3e91103261935edbc88a"
    )
    assert claim_type_digest(historical_072).tagged == (
        "sha256:fb95665d944a9a0bc082dfb6399462e5db5710245db2da57aa3e4510a4ce6826"
    )
    # 0.8.0 active default precedence omits retired environment_binding.
    current_default = literal_claim_type()
    assert current_default.precedence.roles == ("normative", "observation", "derivation")
    assert current_default.precedence.revisable_by_procedures == (
        "normative",
        "observation",
        "derivation",
    )
    assert b"environment_binding" not in render_claim_type(current_default)
    with pytest.raises(ValidationError, match="revisable_by_procedures"):
        ClaimPrecedence(
            roles=("normative", "observation", "derivation"),
            revisable_by_procedures=("environment_binding", "observation"),
        )
    # Absent optional members are omitted, never written as null placeholders.
    for rendered in (render_claim_type(original), render_claim_type(successor)):
        assert b'"subject_scope"' not in rendered
        assert b'"slot_policy"' not in rendered
        assert b'"attestation_consequence_policy"' not in rendered
        assert b"null" not in rendered.replace(b'"predecessor_digest": null', b"")
    assert b'"evidence_freshness"' not in render_claim_type(original)
    assert b'"evidence_freshness"' in render_claim_type(successor)


def test_a_claim_type_commits_a_canonical_attestation_consequence_policy() -> None:
    original = literal_claim_type()
    policy = ClaimAttestationConsequencePolicy(
        rules=(
            ClaimAttestationConsequenceRule(
                rule_id="two-independent-unsure",
                stance="unsure",
                minimum_independent_control_components=2,
            ),
        )
    )
    successor = ClaimType.model_validate(
        {
            **original.model_dump(mode="json"),
            "attestation_consequence_policy": policy.model_dump(mode="json"),
            "lifecycle": ArtifactLifecycle(
                predecessor_digest=claim_type_digest(original).tagged
            ).model_dump(mode="json"),
        }
    )

    rendered = render_claim_type(successor)
    assert parse_claim_type(rendered, path=claim_type_path(successor.predicate)) == successor
    assert b'"attestation_consequence_policy"' in rendered
    assert b'"consequence"' not in rendered
    assert b'"require_current": true' in rendered  # resolution_policy still carries require_current
    assert successor.attestation_consequence_policy is not None
    assert successor.attestation_consequence_policy.rules[0].model_dump(mode="json") == {
        "tag": "playbill-claim-attestation-consequence-rule-v1",
        "rule_id": "two-independent-unsure",
        "stance": "unsure",
        "minimum_independent_control_components": 2,
    }
    assert successor.structure == original.structure
    assert claim_type_digest(successor).tagged != claim_type_digest(original).tagged


def test_persisted_legacy_attestation_consequence_rule_keeps_exact_bytes_and_digest() -> None:
    original = literal_claim_type()
    legacy_payload = {
        **original.model_dump(mode="json"),
        "attestation_consequence_policy": {
            "tag": "playbill-claim-attestation-consequence-policy-v1",
            "rules": [
                {
                    "tag": "playbill-claim-attestation-consequence-rule-v1",
                    "rule_id": "two-independent-unsure",
                    "stance": "unsure",
                    "minimum_independent_control_components": 2,
                    "consequence": "next_claim_attestation_threshold",
                    "require_current": True,
                }
            ],
        },
        "lifecycle": ArtifactLifecycle(
            predecessor_digest=claim_type_digest(original).tagged
        ).model_dump(mode="json"),
    }
    legacy = ClaimType.model_validate(legacy_payload)
    rendered = render_claim_type(legacy)
    assert parse_claim_type(rendered, path=claim_type_path(legacy.predicate)) == legacy
    assert (
        claim_type_digest(legacy).tagged
        == "sha256:c9f4614605de717b6e93632a93462ae4265de33f14f3f583ddd5c2d69a0505d3"
    )
    assert b'"consequence": "next_claim_attestation_threshold"' in rendered

    with pytest.raises(ValidationError, match="omitted, not null"):
        ClaimAttestationConsequenceRule.model_validate(
            {
                "rule_id": "bad-null",
                "stance": "unsure",
                "minimum_independent_control_components": 1,
                "consequence": None,
            }
        )
    with pytest.raises(ValidationError, match="both be omitted or both be present"):
        ClaimAttestationConsequenceRule.model_validate(
            {
                "rule_id": "half-legacy",
                "stance": "unsure",
                "minimum_independent_control_components": 1,
                "consequence": "next_claim_attestation_threshold",
            }
        )
    with pytest.raises(ValidationError, match="both be omitted or both be present"):
        ClaimAttestationConsequenceRule.model_validate(
            {
                "rule_id": "half-legacy-2",
                "stance": "unsure",
                "minimum_independent_control_components": 1,
                "require_current": True,
            }
        )


def test_attestation_consequence_rules_are_nonempty_sorted_unique_and_nonnegative() -> None:
    rule = ClaimAttestationConsequenceRule(
        rule_id="z-rule",
        stance="contradict",
        minimum_independent_control_components=2,
    )
    with pytest.raises(ValidationError, match="at least 1"):
        ClaimAttestationConsequencePolicy(rules=())
    assert (
        ClaimAttestationConsequenceRule(
            rule_id="zero-threshold",
            stance="unsure",
            minimum_independent_control_components=0,
        ).minimum_independent_control_components
        == 0
    )
    with pytest.raises(ValidationError, match="greater than or equal to 0"):
        ClaimAttestationConsequenceRule(
            rule_id="minimum",
            stance="unsure",
            minimum_independent_control_components=-1,
        )
    with pytest.raises(ValidationError, match="sorted and unique"):
        ClaimAttestationConsequencePolicy(
            rules=(
                rule,
                ClaimAttestationConsequenceRule(
                    rule_id="a-rule",
                    stance="unsure",
                    minimum_independent_control_components=2,
                ),
            )
        )


@pytest.mark.parametrize("field", ["subject_scope", "slot_policy"])
def test_claim_type_rejects_removed_non_null_profile_fields(field: str) -> None:
    payload = literal_claim_type().model_dump(mode="json")
    payload[field] = {}

    with pytest.raises(ValidationError, match=field):
        ClaimType.model_validate(payload)


def test_claim_type_rejects_the_removed_v2_envelope() -> None:
    payload = literal_claim_type().model_dump(mode="json")
    payload["artifact_format"] = "playbill-claim-type-v2"

    with pytest.raises(ValidationError, match="artifact_format"):
        ClaimType.model_validate(payload)
    with pytest.raises(ClaimTypeFormatError, match="unsupported ClaimType artifact format"):
        parse_claim_type(
            canonical_bytes(payload) + b"\n",
            path=claim_type_path(literal_claim_type().predicate),
        )


def test_a_claim_type_refuses_a_zero_freshness_horizon() -> None:
    payload = literal_claim_type().model_dump(mode="json")
    payload["evidence_freshness"] = {
        "tag": "playbill-claim-evidence-freshness-v1",
        "stale_after": {"tag": "playbill-duration-v1", "microseconds": 0},
    }
    malformed = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode() + b"\n"
    with pytest.raises(ClaimTypeFreshnessHorizonInvalid):
        parse_claim_type(malformed, path=claim_type_path(literal_claim_type().predicate))


def test_a_horizon_proposal_uses_the_frozen_refusal_code(tmp_path: Path) -> None:
    instance, _owner = initialize_local(tmp_path)
    payload = literal_claim_type().model_dump(mode="json")
    payload["evidence_freshness"] = {
        "tag": "playbill-claim-evidence-freshness-v1",
        "stale_after": {"tag": "playbill-duration-v1", "microseconds": 0},
    }
    base = instance.accepted_coordinate()
    tree = instance.tree_at(base.git_oid)
    tree[claim_type_path(literal_claim_type().predicate)] = canonical_bytes(payload) + b"\n"

    result = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="owner"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/invalid-freshness",
            proposed_base_oid=base.git_oid,
        ),
        candidate_tree=tree,
        timestamp="2026-08-24T21:00:00.000000Z",
    )

    assert result.evaluation.diagnostics[0].code == (
        "cruxible.claim_type.freshness_horizon_invalid"
    )


def test_compact_ordinary_profile_and_expert_input_expand_to_identical_bytes() -> None:

    direct = literal_claim_type().model_copy(
        update={
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(),
            "evidence_requirement": "self",
            "revision_evidence": "replace",
        }
    )
    profile = next(
        item
        for item in CLAIM_TYPE_AUTHORING_PROFILES
        if item.profile_id == "ordinary-project-fact-v2"
    )
    expanded = expand_claim_type_profile(
        ClaimTypeProfileInput(
            profile_id=profile.profile_id,
            profile_digest=profile.profile_digest,
            authoring_source_digest="sha256:" + "61" * 32,
            compiler_digest="sha256:" + "62" * 32,
            structure=direct.structure,
        )
    )

    assert render_claim_type(expanded.claim_type) == render_claim_type(direct)
    assert expanded.evidence.expanded_artifact_digest == claim_type_digest(direct).tagged
    assert expanded.evidence.profile_digest == profile.profile_digest
    assert expanded.evidence.authoring_source_digest == "sha256:" + "61" * 32
    assert expanded.evidence.compiler_digest == "sha256:" + "62" * 32


def test_profile_expansion_refuses_unknown_retired_authority_and_open_overrides() -> None:
    direct = literal_claim_type()
    profile = next(
        item
        for item in CLAIM_TYPE_AUTHORING_PROFILES
        if item.profile_id == "ordinary-project-fact-v2"
    )
    values = {
        "profile_id": profile.profile_id,
        "profile_digest": profile.profile_digest,
        "authoring_source_digest": "sha256:" + "63" * 32,
        "compiler_digest": "sha256:" + "64" * 32,
        "structure": direct.structure,
    }
    with pytest.raises(AuthoringProfileError, match="unknown"):
        expand_claim_type_profile(
            ClaimTypeProfileInput(**{**values, "profile_id": "invented-profile-v1"})
        )
    with pytest.raises(ValidationError, match="authority_parameters"):
        ClaimTypeProfileInput(**{**values, "authority_parameters": None})
    with pytest.raises(AuthoringProfileError, match="override"):
        expand_claim_type_profile(
            ClaimTypeProfileInput(
                **values,
                overrides={"selector": "authority_rule"},
            )
        )


def test_profile_evidence_refuses_forged_expansion_or_override_digest() -> None:
    direct = literal_claim_type()
    profile = next(
        item
        for item in CLAIM_TYPE_AUTHORING_PROFILES
        if item.profile_id == "ordinary-project-fact-v2"
    )
    expansion = expand_claim_type_profile(
        ClaimTypeProfileInput(
            profile_id=profile.profile_id,
            profile_digest=profile.profile_digest,
            authoring_source_digest="sha256:" + "65" * 32,
            compiler_digest="sha256:" + "66" * 32,
            structure=direct.structure,
        )
    )
    forged_output = expansion.evidence.model_copy(
        update={"expanded_output_digest": "sha256:" + "00" * 32}
    )
    with pytest.raises(AuthoringProfileError, match="output digest"):
        verify_claim_type_expansion_evidence(
            forged_output,
            claim_type=direct,
            compiler_digest=expansion.evidence.compiler_digest,
        )
    with pytest.raises(ValidationError, match="overrides digest"):
        expansion.evidence.__class__.model_validate(
            {
                **expansion.evidence.model_dump(mode="json"),
                "overrides": {"conflict_result": "refuse"},
            }
        )


def test_profile_seed_list_is_exact_and_digest_pinned() -> None:
    assert tuple(item.profile_id for item in CLAIM_TYPE_AUTHORING_PROFILES) == (
        "append-only-source-observation-v2",
        "ordinary-project-fact-v2",
        "policy-owner-normative-claim-v2",
        "replay-verifiable-derivation-v3",
        "source-backed-scientific-result-v2",
    )
    assert all(item.profile_digest.startswith("sha256:") for item in CLAIM_TYPE_AUTHORING_PROFILES)


def test_derivation_profile_removes_producer_input_but_verifies_frozen_expansions() -> None:
    profile = next(
        item
        for item in CLAIM_TYPE_AUTHORING_PROFILES
        if item.profile_id == "replay-verifiable-derivation-v3"
    )
    request = ClaimTypeProfileInput(
        profile_id=profile.profile_id,
        profile_digest=profile.profile_digest,
        authoring_source_digest="sha256:" + "65" * 32,
        compiler_digest="sha256:" + "66" * 32,
        structure=literal_claim_type().structure.model_copy(
            update={"permitted_roles": ("derivation",)}
        ),
        parameters={
            "capture_contract": "repo.replace-me",
        },
    )
    expanded = expand_claim_type_profile(request)
    assert expanded.claim_type.artifact_format == "cruxible-claim-type-v11"
    rule = expanded.claim_type.evidence_admission_policy.rules[0]
    assert "allowed_reducer_digests" not in rule.model_dump()
    assert [item.target.qualified for item in rule.capture_contracts] == [
        "CaptureContract:repo.replace-me"
    ]
    with pytest.raises(AuthoringProfileError, match="closed schema"):
        expand_claim_type_profile(
            request.model_copy(
                update={
                    "parameters": {**request.parameters, "reducer_digest": "sha256:" + "bb" * 32}
                }
            )
        )


def test_profile_evidence_and_complete_expansion_are_visible_in_atomic_review(
    tmp_path: Path,
) -> None:
    instance, _owner = initialize_local(tmp_path)

    direct = literal_claim_type().model_copy(
        update={
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(),
            "evidence_requirement": "self",
            "revision_evidence": "replace",
        }
    )
    profile = next(
        item
        for item in CLAIM_TYPE_AUTHORING_PROFILES
        if item.profile_id == "ordinary-project-fact-v2"
    )
    expansion = expand_claim_type_profile(
        ClaimTypeProfileInput(
            profile_id=profile.profile_id,
            profile_digest=profile.profile_digest,
            authoring_source_digest="sha256:" + "71" * 32,
            compiler_digest=current_compiler_coordinate().rule_digest,
            structure=direct.structure,
        )
    )
    base = instance.accepted_coordinate()
    path = claim_type_path(direct.predicate)
    proposal = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="owner"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/profile-review",
            proposed_base_oid=base.git_oid,
            claim_type_expansions=(expansion.evidence,),
        ),
        candidate_tree={**instance.tree_at(base.git_oid), path: render_claim_type(direct)},
        timestamp="2026-08-16T17:00:00.000000Z",
    )
    assert proposal.candidate is not None

    review = service_review_playbill_proposal(
        instance,
        proposal_id=proposal.admission.proposal_id,
        access=BodyAccessContext(principal_id="owner", can_read_body=False),
        detail=True,
    )
    assert len(review.members) == 1
    assert review.members[0].law_evidence == {
        "law_evidence_digest": review.candidate.members[0].law_evidence_digest
    }
    result = review.candidate.law_evidence[0].result
    assert result["expanded_claim_type"] == direct.model_dump(mode="json")
    assert result["authoring_expansion"] == expansion.evidence.model_dump(mode="json")
    assert review.members[0].closure_role == "authored"


def test_current_claim_type_has_no_producer_dependencies():
    from cruxible_client.contracts.artifacts import ArtifactPin
    from cruxible_core.compiler.projection_artifacts import parse_projection_tree

    definition = literal_claim_type().model_copy(
        update=claim_type_changes(
            value_type={"type": "string"}, evidence_admission_policy=ClaimEvidenceAdmissionPolicy()
        )
    )
    definition = ClaimType.model_validate(definition.model_dump())
    producer = ArtifactPin(
        role="producer",
        target=ArtifactIdentity(kind="Procedure", name="derive"),
        artifact_digest="sha256:" + "aa" * 32,
    )
    with pytest.raises(ValueError, match="cannot depend"):
        ClaimType.model_validate({**definition.model_dump(), "pins": [producer]})
    tree = {claim_type_path(definition.predicate): render_claim_type(definition)}
    parsed = parse_projection_tree(tree)
    assert parsed.envelopes[0].artifact_digest == claim_type_digest(definition).tagged


def test_current_admission_refuses_a_producer_allowlist_as_a_removed_rule(tmp_path):
    """Producer authorization belongs to Procedure mandates: no evidence rule names reducers.

    The exact-digest rule that carried an allowlist is a removed format, so a
    candidate stating one is refused as malformed, never read as authority.
    """

    instance, _owner = initialize_local(tmp_path)
    definition = literal_claim_type().model_copy(update={"permitted_roles": ("derivation",)})
    payload = definition.model_dump(mode="json")
    payload["evidence_admission_policy"] = {
        "tag": "playbill-claim-evidence-admission-policy-v1",
        "rules": [
            {
                "tag": "playbill-claim-evidence-admission-rule-v1",
                "rule_id": "old-reducer",
                "claim_roles": ["derivation"],
                "capture_contract_digests": ["sha256:" + "aa" * 32],
                "evidence_kinds": ["derived"],
                "admission": "derivational",
                "subject_binding": "exact_claim_subject",
                "allowed_reducer_digests": ["sha256:" + "bb" * 32],
            }
        ],
    }
    path = claim_type_path(definition.predicate)
    with pytest.raises(ClaimTypeFormatError, match="failed strict validation"):
        parse_claim_type(canonical_bytes(payload) + b"\n", path=path)
    base = instance.accepted_coordinate()
    proposal = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="owner"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/old-reducer", proposed_base_oid=base.git_oid
        ),
        candidate_tree={
            **instance.tree_at(base.git_oid),
            path: canonical_bytes(payload) + b"\n",
        },
        timestamp="2026-08-16T17:00:00.000000Z",
    )
    assert proposal.candidate is None
    assert [d.code for d in proposal.evaluation.diagnostics] == [
        "cruxible.claim_type.format_invalid"
    ]
