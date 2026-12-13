"""ClaimType input: progressive defaults, merge-patch edits, public names and lints."""

from __future__ import annotations

from pathlib import Path

import pytest

from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.authoring.inputs import (
    AuthoringInputError,
    ChangeSetInput,
    ClaimTypeSuccessionInput,
    lower_authoring_input,
)
from cruxible_client.contracts.authoring.models import (
    ChangeSetAuthoringPayload,
    ClaimTypeSuccessionDependent,
    ClaimTypeSuccessionMember,
)
from cruxible_client.contracts.authoring_profiles import _contract_ref as profile_contract_ref
from cruxible_client.contracts.builtin_claim_types import SEMANTIC_ALIAS_CLAIM_TYPE
from cruxible_client.contracts.captures import COORDINATOR_SELF_SOURCE_CONTRACT_ID
from cruxible_client.contracts.claim_types import (
    CLAIM_TYPE_FORMAT,
    claim_type_digest,
    claim_type_path,
    parse_claim_type,
    render_claim_type,
)
from cruxible_client.contracts.subject_kinds import KeyClaimTypeShape, key_claim_type_problem
from cruxible_client.contracts.temporal import parse_iso_duration_microseconds
from cruxible_core.claims.claim_type_inputs import (
    ClaimTypeEvidenceRulesRequired,
    ClaimTypeInputIncomplete,
    ClaimTypeInputRecord,
    claim_type_input_defaults,
    claim_type_input_template,
    lint_claim_type_input,
    lower_claim_type_input,
)
from cruxible_core.service.claims.claim_types import (
    BuiltinClaimTypeAlreadyAdopted,
    BuiltinClaimTypeSuperseded,
    service_propose_playbill_builtin_claim_type,
    service_propose_playbill_claim_type_input,
)
from tests.core_support._support import initialize_local
from tests.test_authoring.test_authoring_preflight import TIMESTAMP
from tests.test_claims.test_claim_type_migrations import _accepted_claim_world, _claim_type

_MINIMAL = {
    "predicate": "catalog.part.price",
    "allowed_subject_kinds": ["catalog.part"],
    "value": "int",
    "cardinality": "one",
}


def _lower(record: dict[str, object], tree: dict[str, bytes] | None = None):  # type: ignore[no-untyped-def]
    return lower_claim_type_input(ClaimTypeInputRecord.model_validate(record), tree=tree or {})


def test_a_minimal_claim_type_and_its_spelled_out_form_are_one_digest() -> None:
    minimal = ClaimTypeInputRecord.model_validate(_MINIMAL)
    expanded = claim_type_input_defaults(minimal, None)

    assert expanded.permitted_roles == ("normative",)
    assert expanded.admission_policy == {
        "corroboration_requirements": [],
        "freeze_requirements": [],
    }
    assert expanded.resolution_policy is not None
    assert expanded.resolution_policy["selector"] == "only_contender"
    (rule,) = expanded.evidence_admission_policy["rules"]  # type: ignore[index]
    # The default own-words rule names the contract by its public name.
    assert rule["capture_contracts"] == ["cruxible.coordinator-self-source-v1"]
    lowered = _lower(_MINIMAL)
    assert claim_type_digest(lowered) == claim_type_digest(
        lower_claim_type_input(expanded, tree={})
    )
    (stored,) = lowered.evidence_admission_policy.rules  # type: ignore[union-attr]
    assert stored.capture_contracts[0].target.name == COORDINATOR_SELF_SOURCE_CONTRACT_ID
    assert lowered.evidence_requirement == "self"
    assert lowered.revision_evidence == "replace"
    # The wire carries exactly the stated fields, so a server re-reads the same record.
    assert set(minimal.model_dump(mode="json")) == set(_MINIMAL)


def test_defaults_follow_the_stated_role_cardinality_and_sources() -> None:
    lowered = _lower(
        {
            **_MINIMAL,
            "cardinality": "many",
            "default_role": "observation",
            "evidence": ["repo.parts"],
        }
    )

    assert lowered.permitted_roles == ("observation",)
    assert lowered.resolution_policy.selector == "all"
    assert lowered.evidence_requirement == "captured"
    assert [rule.rule_id for rule in lowered.evidence_admission_policy.rules] == [
        "evidence",
    ]


def test_a_new_claim_type_states_what_no_default_can_fill() -> None:
    with pytest.raises(ClaimTypeInputIncomplete, match="states cardinality"):
        _lower({"predicate": "catalog.part.price", "value": "string{max_len: 256}"})
    with pytest.raises(ClaimTypeEvidenceRulesRequired, match="evidence: "):
        _lower({**_MINIMAL, "evidence_requirement": "captured"})
    with pytest.raises(ValueError, match="cannot be null"):
        ClaimTypeInputRecord.model_validate({**_MINIMAL, "cardinality": None})


def test_an_edit_states_only_what_changes_and_keeps_the_rest() -> None:
    original = _lower(
        {**_MINIMAL, "cardinality": "many", "permitted_roles": ["normative", "observation"]}
    )
    tree = {claim_type_path(original.predicate): render_claim_type(original)}

    edited = _lower({"predicate": original.predicate, "description": "Price in cents."}, tree)

    assert edited.description == "Price in cents."
    assert edited.lifecycle.predecessor_digest == claim_type_digest(original).tagged
    before = original.model_dump(mode="json")
    after = edited.model_dump(mode="json")
    assert {key for key in after if after[key] != before.get(key)} == {
        "description",
        "lifecycle",
    }


def test_durations_take_iso_8601_and_store_microseconds() -> None:
    lowered = _lower(
        {**_MINIMAL, "evidence_freshness": {"stale_after": "P30D"}, "unsure_hold_for": "PT12H"}
    )

    assert lowered.evidence_freshness is not None
    assert lowered.evidence_freshness.stale_after.microseconds == 30 * 86_400_000_000
    assert lowered.unsure_hold_for is not None
    assert lowered.unsure_hold_for.microseconds == 12 * 3_600_000_000
    assert parse_iso_duration_microseconds("P1W") == 7 * 86_400_000_000
    assert parse_iso_duration_microseconds("PT1.5S") == 1_500_000
    with pytest.raises(ValueError, match="P30D"):
        parse_iso_duration_microseconds("30 days")


def test_native_number_and_integer_types_land_without_schema_translation() -> None:
    assert _lower({**_MINIMAL, "value": "number"}).value.kind == "number"
    assert _lower(_MINIMAL).value.kind == "int"


def test_a_rule_names_a_reserved_contract_by_either_spelling() -> None:
    def rule_with(name: str) -> dict[str, object]:
        return {
            **_MINIMAL,
            "evidence_admission_policy": {
                "rules": [
                    {
                        "rule_id": "self",
                        "claim_roles": ["normative"],
                        "capture_contracts": [name],
                        "admission": "direct",
                        "subject_binding": "exact_claim_subject",
                    }
                ]
            },
        }

    public = _lower(rule_with("cruxible.coordinator-self-source-v1"))
    stored = _lower(rule_with(COORDINATOR_SELF_SOURCE_CONTRACT_ID))
    qualified = _lower(rule_with("CaptureContract:cruxible.coordinator-self-source-v1"))
    assert claim_type_digest(public) == claim_type_digest(stored) == claim_type_digest(qualified)
    assert (
        profile_contract_ref({"contract": "cruxible.foreign-source.repo.x"}, "contract").target.name
        == "playbill.foreign-source.repo.x"
    )


def test_the_template_is_minimal_and_keys_a_subject_kind() -> None:
    template = claim_type_input_template()
    dumped = template.model_dump(mode="json")

    assert dumped == {"predicate": "project.work_item.status", "cardinality": "one"}
    assert "evidence_admission_policy" not in dumped
    assert "playbill." not in str(claim_type_input_template(expanded=True).model_dump())
    lowered = lower_claim_type_input(template, tree={})
    assert lowered.artifact_format == CLAIM_TYPE_FORMAT
    assert lowered.canonical_form == ("nfc", "trim")
    shape = KeyClaimTypeShape(
        predicate=template.predicate,
        live=True,
        artifact_format=lowered.artifact_format,
        object_kind="literal",
        cardinality=lowered.cardinality,
        allowed_subject_kinds=lowered.allowed_subject_kinds,
    )
    assert key_claim_type_problem("project.work_item", shape, template.predicate) is None
    elsewhere = shape.model_copy(update={"allowed_subject_kinds": ("project.other",)})
    problem = key_claim_type_problem("project.work_item", elsewhere, template.predicate)
    assert problem is not None and "must be about project.work_item only" in problem


def test_lint_only_requests_a_description_for_own_words_on_a_fresh_instance(tmp_path: Path) -> None:
    instance, _owner = initialize_local(tmp_path)

    lint = lint_claim_type_input(
        instance,
        ClaimTypeInputRecord.model_validate(_MINIMAL),
        coordinate=instance.accepted_coordinate(),
    )

    assert [warning.code for warning in lint.warnings] == [
        "cruxible.claim_type.description_missing"
    ]


def test_lint_names_an_unadmitted_role_and_a_reserved_field_name(tmp_path: Path) -> None:
    instance, _owner = initialize_local(tmp_path)
    record = ClaimTypeInputRecord.model_validate(
        {
            **_MINIMAL,
            "predicate": "catalog.part.kind",
            "permitted_roles": ["normative", "observation"],
            "evidence_admission_policy": {
                "rules": [
                    {
                        "rule_id": "self",
                        "claim_roles": ["normative"],
                        "capture_contracts": ["cruxible.coordinator-self-source-v1"],
                        "admission": "direct",
                        "subject_binding": "exact_claim_subject",
                    }
                ]
            },
        }
    )

    lint = lint_claim_type_input(instance, record, coordinate=instance.accepted_coordinate())

    by_code = {item.code: item for item in lint.warnings}
    assert set(by_code) == {
        "cruxible.claim_type.description_missing",
        "cruxible.claim_type.field_name_reserved",
        "cruxible.claim_type.permitted_role_unadmitted",
    }
    assert by_code["cruxible.claim_type.permitted_role_unadmitted"].field_path == (
        "$.permitted_roles[1]"
    )
    assert by_code["cruxible.claim_type.field_name_reserved"].replacement_rule_fragment == {
        "reserved_field_name": "kind"
    }


def test_lint_does_not_warn_when_a_family_rule_covers_an_anticipated_source(
    tmp_path: Path,
) -> None:
    """D1 (2026-11-06): a family entry's membership is open (the catalog decides
    who joins it, never this lint), so an anticipated workspace-file source and
    a family-only rule must not read as an unaccepted or unadmitted contract.
    """

    instance, _owner = initialize_local(tmp_path)
    record = ClaimTypeInputRecord.model_validate(
        {
            **_MINIMAL,
            "predicate": "catalog.part.notes",
            "permitted_roles": ["observation"],
            "evidence_admission_policy": {
                "rules": [
                    {
                        "rule_id": "workspace",
                        "claim_roles": ["observation"],
                        "capture_contract_families": ["workspace_file"],
                        "admission": "direct",
                        "subject_binding": "exact_claim_subject",
                    }
                ]
            },
        }
    )

    lint = lint_claim_type_input(
        instance,
        record,
        coordinate=instance.accepted_coordinate(),
        anticipated_source_ids=("repo.family-fixture",),
    )

    codes = {item.code for item in lint.warnings}
    assert "cruxible.claim_type.evidence_policy_admits_no_accepted_contract" not in codes
    assert "cruxible.claim_type.anticipated_source_contract_omitted" not in codes


def test_adopting_a_builtin_the_instance_holds_refuses_with_the_read(tmp_path: Path) -> None:
    instance, _owner = initialize_local(tmp_path)
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    path = claim_type_path(SEMANTIC_ALIAS_CLAIM_TYPE.predicate)
    if path not in tree:
        pytest.skip("this genesis seeds no semantic.alias")
    held = parse_claim_type(tree[path], path=path)
    error = (
        BuiltinClaimTypeAlreadyAdopted
        if held == SEMANTIC_ALIAS_CLAIM_TYPE
        else BuiltinClaimTypeSuperseded
    )

    with pytest.raises(error, match="cruxible get ClaimType:semantic.alias"):
        service_propose_playbill_builtin_claim_type(
            instance,
            builtin="semantic.alias",
            actor_id="owner",
            proposal_name="adopt-alias",
            timestamp=TIMESTAMP,
        )


def test_an_edit_of_a_claim_type_with_live_claims_carries_them(tmp_path: Path) -> None:
    instance, claim_identity, _owner = _accepted_claim_world(tmp_path)

    result = service_propose_playbill_claim_type_input(
        instance,
        input=ClaimTypeInputRecord.model_validate(
            {"predicate": _claim_type().predicate, "description": "Where the item stands."}
        ),
        actor_id="owner",
        proposal_name="describe-status",
        timestamp="2026-08-21T12:30:00.000000Z",
    )

    proposal = result.proposal.proposal
    assert proposal.evaluation.verdict == "candidate", proposal.evaluation.diagnostics
    assert proposal.candidate is not None
    changed = {member.path for member in proposal.candidate.members}
    assert claim_type_path(_claim_type().predicate) in changed
    assert any(claim_identity.removeprefix("Claim:") in path for path in changed)


def test_unsorted_succession_dependents_are_sorted_and_a_shape_error_is_typed() -> None:
    successor = SEMANTIC_ALIAS_CLAIM_TYPE.model_copy(
        update={
            "lifecycle": SEMANTIC_ALIAS_CLAIM_TYPE.lifecycle.model_copy(
                update={"predecessor_digest": "sha256:" + "0" * 64}
            )
        }
    )
    dependents = tuple(
        ClaimTypeSuccessionDependent(
            identity=ArtifactIdentity(kind="Claim", name=name), disposition="successor"
        )
        for name in ("CLM-" + "b" * 32, "CLM-" + "a" * 32)
    )
    lowered = lower_authoring_input(
        ChangeSetInput(
            kind="change_set",
            members=(
                ClaimTypeSuccessionInput(
                    kind="claim_type_succession", successor=successor, dependents=dependents
                ),
            ),
        )
    )
    assert isinstance(lowered, ChangeSetAuthoringPayload)
    (member,) = lowered.members
    assert isinstance(member, ClaimTypeSuccessionMember)
    assert [item.identity.name for item in member.dependents] == sorted(
        item.identity.name for item in dependents
    )

    with pytest.raises(AuthoringInputError) as refused:
        lower_authoring_input(
            ChangeSetInput(
                kind="change_set",
                members=(
                    ClaimTypeSuccessionInput(
                        kind="claim_type_succession", successor=SEMANTIC_ALIAS_CLAIM_TYPE
                    ),
                ),
            )
        )
    assert refused.value.code == "cruxible.authoring.input_invalid"
    assert refused.value.field_path == "input.members[0]"
    assert "names the predecessor it succeeds" in refused.value.message


def test_only_predicate_and_cardinality_are_required() -> None:
    minimal = {"predicate": "catalog.part.name", "cardinality": "one"}
    lowered = _lower(minimal)
    assert lowered.allowed_subject_kinds == ("catalog.part",)
    assert lowered.value.kind == "string"
    assert lowered.value.max_len is None
    assert lowered.canonical_form == ("nfc", "trim")
    assert lowered.artifact_format == CLAIM_TYPE_FORMAT
    assert claim_type_digest(lowered) == claim_type_digest(
        _lower(
            {
                **minimal,
                "allowed_subject_kinds": ["catalog.part"],
                "value": "string",
                "canonical_form": ["nfc", "trim"],
            }
        )
    )


@pytest.mark.parametrize(
    "roles",
    [
        {"default_role": "observation"},
        {"permitted_roles": ["observation"]},
    ],
)
def test_observation_only_requires_a_source(roles: dict[str, object]) -> None:
    with pytest.raises(ClaimTypeEvidenceRulesRequired):
        _lower({**_MINIMAL, **roles})
    assert (
        _lower({**_MINIMAL, **roles, "evidence_requirement": "self"}).evidence_requirement == "self"
    )
    explicit = _lower({**_MINIMAL, **roles, "evidence_admission_policy": {"rules": []}})
    assert explicit.evidence_requirement == "captured"


def test_mixed_roles_keep_self_and_explicit_requirement_wins() -> None:
    assert (
        _lower({**_MINIMAL, "permitted_roles": ["normative", "observation"]}).evidence_requirement
        == "self"
    )
    assert _lower({**_MINIMAL, "evidence_requirement": "none"}).evidence_requirement == "none"


@pytest.mark.parametrize("value_type", ["string{max_len: 256}", "enum[yes, no]"])
def test_string_canonical_form_defaults_and_explicit_overrides(value_type: str) -> None:
    record = {"predicate": "catalog.part.name", "cardinality": "one", "value": value_type}
    assert _lower(record).canonical_form == ("nfc", "trim")
    assert _lower({**record, "canonical_form": []}).canonical_form == ()
    assert _lower({**record, "canonical_form": ["casefold"]}).canonical_form == ("casefold",)
    # ``null`` states no transform, exactly as ``[]`` does.
    assert _lower({**record, "canonical_form": None}).canonical_form == ()
    prior = _lower({**record, "canonical_form": ["casefold"]})
    tree = {claim_type_path(prior.predicate): render_claim_type(prior)}
    assert _lower(
        {"predicate": prior.predicate, "description": "A name."}, tree
    ).canonical_form == ("casefold",)


def test_native_value_selects_canonical_defaults_and_retired_forms_refuse() -> None:
    minimal = {"predicate": "catalog.part.price", "cardinality": "one"}
    integer = _lower({**minimal, "value": "int"})
    assert integer.value.kind == "int" and integer.canonical_form == ()
    subject = _lower({**minimal, "value": "subject<catalog.vendor>"})
    assert subject.value.subject_kinds == ("catalog.vendor",)
    assert subject.canonical_form == ()
    with pytest.raises(ValueError, match="prose lives in Documents"):
        _lower({**minimal, "object_kind": "exact_content"})
    with pytest.raises(ValueError, match="value"):
        _lower({**minimal, "literal_schema": {"type": "string"}})
    assert _lower(
        {**minimal, "allowed_subject_kinds": ["catalog.other", "catalog.part"]}
    ).allowed_subject_kinds == ("catalog.other", "catalog.part")


def test_security_kit_full_claim_type_keeps_identical_bytes() -> None:
    # Historical v0.5.0 security kit declaration stays byte-identical on parse/render,
    # and newly authoring it with active 3-role precedence still lets explicit [trim]
    # beat [nfc, trim].
    from pydantic import ValidationError

    path = Path(__file__).with_name("fixtures") / "security-release-version.json"
    original = path.read_bytes()
    artifact = parse_claim_type(original, path=claim_type_path("security.release.version"))
    assert render_claim_type(artifact) == original
    dumped = artifact.model_dump(
        mode="json",
        exclude={"artifact_format", "identity", "lifecycle"},
    )
    with pytest.raises(ValidationError, match="environment_binding"):
        ClaimTypeInputRecord.model_validate(dumped)
    active_dumped = {
        **dumped,
        "precedence": {
            "roles": ["normative", "observation", "derivation"],
            "revisable_by_procedures": ["observation", "derivation"],
        },
    }
    record = ClaimTypeInputRecord.model_validate(active_dumped)
    lowered = lower_claim_type_input(record, tree={})
    assert lowered.canonical_form == ("trim",)
    expected = artifact.model_copy(update={"precedence": lowered.precedence})
    assert render_claim_type(lowered) == render_claim_type(expected)


def test_historical_claim_type_edits_preserve_roles_while_new_retired_refuse() -> None:
    """Editing an accepted historical 4-role ClaimType preserves inherited roles, while
    explicitly authoring retired 'environment_binding' in any input field refuses."""

    from pydantic import ValidationError

    from cruxible_client.contracts.claim_type_inputs import ClaimTypeDefaultRoleNotPermitted
    from cruxible_client.contracts.claim_types import ClaimPrecedence
    from cruxible_client.contracts.policies import (
        ClaimEvidenceAdmissionPolicy,
        ClaimEvidenceAdmissionRule,
    )
    from tests.support.claim_types import claim_type as build_claim_type

    historical = build_claim_type(
        predicate="catalog.part.env_status",
        allowed_subject_kinds=["catalog.part"],
        permitted_roles=["derivation", "environment_binding", "normative", "observation"],
        default_role="environment_binding",
        precedence=ClaimPrecedence(
            roles=("normative", "environment_binding", "observation", "derivation"),
            revisable_by_procedures=("environment_binding", "observation", "derivation"),
        ),
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
            rules=(
                ClaimEvidenceAdmissionRule(
                    rule_id="legacy",
                    claim_roles=("environment_binding", "normative"),
                    capture_contracts=(COORDINATOR_SELF_SOURCE_CONTRACT_ID,),
                    admission="direct",
                    subject_binding="exact_claim_subject",
                ),
            )
        ),
    )
    tree = {claim_type_path(historical.predicate): render_claim_type(historical)}

    # Description-only edit succeeds and preserves inherited historical roles/precedence/policy.
    edit_record = ClaimTypeInputRecord.model_validate(
        {"predicate": historical.predicate, "description": "Updated description."}
    )
    expanded = claim_type_input_defaults(edit_record, historical)
    edited = lower_claim_type_input(edit_record, tree=tree)
    assert claim_type_digest(edited) == claim_type_digest(
        lower_claim_type_input(expanded, tree=tree)
    )
    assert edited.description == "Updated description."
    assert edited.permitted_roles == historical.permitted_roles
    assert edited.precedence == historical.precedence
    assert edited.evidence_admission_policy == historical.evidence_admission_policy
    assert edited.default_role == "environment_binding"

    # Dropping environment_binding from permitted_roles without clearing inherited default_role
    # refuses as stale instead of silently dropping it; passing default_role=None clears it.
    with pytest.raises(ClaimTypeDefaultRoleNotPermitted, match="environment_binding"):
        lower_claim_type_input(
            ClaimTypeInputRecord.model_validate(
                {"predicate": historical.predicate, "permitted_roles": ["normative"]}
            ),
            tree=tree,
        )
    cleared = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": historical.predicate,
                "permitted_roles": ["normative"],
                "default_role": None,
            }
        ),
        tree=tree,
    )
    assert cleared.default_role is None
    assert cleared.permitted_roles == ("normative",)

    # Updating evidence shorthand on a historical 4-role ClaimType emits only active roles.
    with_evidence = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {"predicate": historical.predicate, "evidence": ["repo.parts"]}
        ),
        tree=tree,
    )
    assert with_evidence.permitted_roles == historical.permitted_roles
    assert all(
        "environment_binding" not in rule.claim_roles
        for rule in with_evidence.evidence_admission_policy.rules
    )

    # Explicitly authoring retired 'environment_binding' refuses in every role-bearing field.
    bad_inputs: list[dict[str, object]] = [
        {**_MINIMAL, "permitted_roles": ["environment_binding", "normative"]},
        {**_MINIMAL, "default_role": "environment_binding"},
        {
            **_MINIMAL,
            "precedence": {
                "roles": ["normative", "environment_binding", "observation", "derivation"],
                "revisable_by_procedures": ["observation", "derivation"],
            },
        },
        {
            **_MINIMAL,
            "precedence": {
                "roles": ["normative", "environment_binding", "observation", "derivation"],
                "revisable_by_procedures": ["environment_binding", "observation", "derivation"],
            },
        },
        {
            **_MINIMAL,
            "evidence_admission_policy": {
                "rules": [
                    {
                        "rule_id": "bad",
                        "claim_roles": ["environment_binding"],
                        "capture_contracts": ["cruxible.coordinator-self-source-v1"],
                        "admission": "direct",
                        "subject_binding": "exact_claim_subject",
                    }
                ]
            },
        },
        # Also refused when targeting a historical predecessor predicate.
        {
            "predicate": historical.predicate,
            "permitted_roles": ["environment_binding", "normative"],
        },
        {"predicate": historical.predicate, "default_role": "environment_binding"},
        {
            "predicate": historical.predicate,
            "precedence": {
                "roles": ["normative", "environment_binding", "observation", "derivation"],
                "revisable_by_procedures": ["environment_binding", "observation", "derivation"],
            },
        },
        {
            "predicate": historical.predicate,
            "evidence_admission_policy": {
                "rules": [
                    {
                        "rule_id": "bad",
                        "claim_roles": ["environment_binding"],
                        "capture_contracts": ["cruxible.coordinator-self-source-v1"],
                        "admission": "direct",
                        "subject_binding": "exact_claim_subject",
                    }
                ]
            },
        },
    ]
    for bad in bad_inputs:
        with pytest.raises(ValidationError, match="environment_binding"):
            ClaimTypeInputRecord.model_validate(bad)


def test_full_claim_type_authoring_and_live_admission_reject_new_or_widened_retired_role(
    tmp_path: Path,
) -> None:
    """ClaimTypeAuthoringPayload and live proposal admission refuse new or widened
    environment_binding, while historical replay and non-widening edits preserve it."""

    from pydantic import ValidationError

    from cruxible_client.contracts.artifacts import ArtifactLifecycle
    from cruxible_client.contracts.authoring.models import ClaimTypeAuthoringPayload
    from cruxible_client.contracts.captures import COORDINATOR_SELF_SOURCE_CONTRACT_ID
    from cruxible_client.contracts.claim_types import (
        ClaimPrecedence,
        parse_claim_type,
    )
    from cruxible_client.contracts.policies import (
        ClaimEvidenceAdmissionPolicy,
        ClaimEvidenceAdmissionRule,
    )
    from cruxible_core.proposals.proposals import (
        ProposalAdmissionRequest,
        evaluate_proposal_tree,
    )
    from tests.core_support._write_support import OWNER, seed_write_surface

    base_active = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": "legacy.item.status",
                "cardinality": "one",
                "evidence_admission_policy": {"rules": []},
            }
        ),
        tree={},
    )
    historical_precedence = ClaimPrecedence(
        roles=("normative", "environment_binding", "observation", "derivation"),
        revisable_by_procedures=("environment_binding", "observation", "derivation"),
    )
    historical_variants = [
        base_active.model_copy(
            update={
                "permitted_roles": ("environment_binding", "normative"),
                "precedence": historical_precedence,
            }
        ),
        base_active.model_copy(
            update={
                "permitted_roles": ("environment_binding", "normative"),
                "default_role": "environment_binding",
                "precedence": historical_precedence,
            }
        ),
        base_active.model_copy(
            update={
                "precedence": ClaimPrecedence(
                    roles=("normative", "environment_binding", "observation", "derivation"),
                    revisable_by_procedures=("observation", "derivation"),
                )
            }
        ),
        base_active.model_copy(
            update={
                "precedence": historical_precedence,
            }
        ),
        base_active.model_copy(
            update={
                "permitted_roles": ("environment_binding", "normative"),
                "precedence": historical_precedence,
                "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(
                    rules=(
                        ClaimEvidenceAdmissionRule(
                            rule_id="legacy",
                            claim_roles=("environment_binding", "normative"),
                            capture_contracts=(COORDINATOR_SELF_SOURCE_CONTRACT_ID,),
                            admission="direct",
                            subject_binding="exact_claim_subject",
                        ),
                    )
                ),
            }
        ),
    ]

    # Full ClaimType authoring payload refuses every newly authored retired-role variant.
    for variant in historical_variants:
        with pytest.raises(ValidationError, match="environment_binding"):
            ClaimTypeAuthoringPayload(claim_type=variant)

    instance, _owner = seed_write_surface(tmp_path)
    head = instance.accepted_coordinate()
    base_tree = instance.tree_at(head.git_oid)
    path = claim_type_path(base_active.predicate)

    # Live proposal admission refuses every newly authored retired-role variant.
    for index, variant in enumerate(historical_variants):
        candidate_tree = dict(base_tree)
        candidate_tree[path] = render_claim_type(variant)
        proposed = instance.proposal_service().submit(
            actor=OWNER,
            request=ProposalAdmissionRequest(
                target_ref=f"refs/proposals/owner/retired-ct-{index}",
                proposed_base_oid=head.git_oid,
            ),
            candidate_tree=candidate_tree,
            timestamp="2026-12-12T12:00:00.000000Z",
        )
        assert proposed.evaluation.verdict == "refused"
        assert any(
            diag.code == "cruxible.claim_type.retired_claim_role"
            for diag in proposed.evaluation.diagnostics
        )

    # Historical replay preserves frozen retired-role ClaimTypes cleanly.
    replay_tree = dict(base_tree)
    replay_tree[path] = render_claim_type(historical_variants[1])
    replayed = evaluate_proposal_tree(
        base_tree=base_tree,
        current_tree=base_tree,
        proposed_tree=replay_tree,
        current=head,
        bodies=instance.body_store(),
        timestamp="2026-12-12T12:00:00.000000Z",
        rebased=False,
        actor_id=OWNER.actor_id,
        replaying_accepted=True,
    )
    assert replayed.candidate is not None
    assert replayed.diagnostics == ()

    # Genesis-seeded semantic.alias carries historical precedence with environment_binding.
    # A non-widening edit (description-only) is accepted live, while widening it refuses.
    alias_path = claim_type_path("semantic.alias")
    alias_prior = parse_claim_type(base_tree[alias_path], path=alias_path)
    assert "environment_binding" in alias_prior.precedence.roles
    assert "environment_binding" not in alias_prior.permitted_roles

    description_edit = alias_prior.model_copy(
        update={
            "description": "Updated alias description.",
            "lifecycle": ArtifactLifecycle(
                predecessor_digest=claim_type_digest(alias_prior).tagged
            ),
        }
    )
    edit_tree = dict(base_tree)
    edit_tree[alias_path] = render_claim_type(description_edit)
    accepted_edit = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/alias-description-edit",
            proposed_base_oid=head.git_oid,
        ),
        candidate_tree=edit_tree,
        timestamp="2026-12-12T12:00:00.000000Z",
    )
    assert accepted_edit.evaluation.verdict == "candidate"
    assert accepted_edit.evaluation.diagnostics == ()

    widened_edit = alias_prior.model_copy(
        update={
            "permitted_roles": ("environment_binding", *alias_prior.permitted_roles),
            "default_role": "environment_binding",
            "lifecycle": ArtifactLifecycle(
                predecessor_digest=claim_type_digest(alias_prior).tagged
            ),
        }
    )
    widened_tree = dict(base_tree)
    widened_tree[alias_path] = render_claim_type(widened_edit)
    refused_widen = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/alias-widen-retired-role",
            proposed_base_oid=head.git_oid,
        ),
        candidate_tree=widened_tree,
        timestamp="2026-12-12T12:00:00.000000Z",
    )
    assert refused_widen.evaluation.verdict == "refused"
    assert any(
        diag.code == "cruxible.claim_type.retired_claim_role"
        for diag in refused_widen.evaluation.diagnostics
    )


def test_minimal_input_lints_description_and_undeclared_inferred_kind(tmp_path: Path) -> None:
    from cruxible_client import contracts

    instance, _owner = initialize_local(tmp_path)
    lint = lint_claim_type_input(
        instance,
        ClaimTypeInputRecord(predicate="catalog.part.name", cardinality="one"),
        coordinate=instance.accepted_coordinate(),
    )
    by_code = {warning.code: warning for warning in lint.warnings}
    assert set(by_code) == {
        "cruxible.claim_type.description_missing",
        "cruxible.claim_type.subject_kind_undeclared",
    }
    description = by_code["cruxible.claim_type.description_missing"]
    assert description.field_path == "$.description"
    assert description.replacement_rule_fragment == {
        "description": "<what one value of this field means>"
    }
    undeclared = by_code["cruxible.claim_type.subject_kind_undeclared"]
    assert undeclared.field_path == "$.allowed_subject_kinds"
    assert undeclared.replacement_rule_fragment == {"allowed_subject_kinds": ["catalog.part"]}
    assert contracts.ClaimTypeProposalLint.model_validate(lint.model_dump(mode="json")).warnings


@pytest.mark.parametrize("size", [10, 1000])
@pytest.mark.parametrize("declaration", ["accepted", "same_set", "absent", "retired"])
def test_inferred_kind_lint_does_one_indexed_lookup_at_two_sizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int, declaration: str
) -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace

    from cruxible_client.contracts.artifacts import ArtifactLifecycle
    from tests.core_support._subject_kind_support import minted_subject_kind

    instance, _owner = initialize_local(tmp_path)
    sources = {
        f"SubjectKind:catalog.other_{index}": minted_subject_kind(f"catalog.other_{index}")
        for index in range(size)
    }
    if declaration in {"accepted", "retired"}:
        kind = minted_subject_kind("catalog.part")
        if declaration == "retired":
            kind = kind.model_copy(update={"lifecycle": ArtifactLifecycle(state="retired")})
        sources["SubjectKind:catalog.part"] = kind
    reads: list[str] = []

    def source(identity: str):  # type: ignore[no-untyped-def]
        reads.append(identity)
        return sources.get(identity)

    projection = SimpleNamespace(typed=SimpleNamespace(source=source, envelopes=lambda **_: ()))
    monkeypatch.setattr(instance, "bind_accepted_projection", lambda _: nullcontext(projection))
    lint = lint_claim_type_input(
        instance,
        ClaimTypeInputRecord(
            predicate="catalog.part.name", cardinality="one", description="The part's name."
        ),
        coordinate=instance.accepted_coordinate(),
        declared_subject_kinds=frozenset({"catalog.part"})
        if declaration == "same_set"
        else frozenset(),
    )
    assert reads == ["ClaimType:catalog.part.name"] + (
        [] if declaration == "same_set" else ["SubjectKind:catalog.part"]
    )
    assert [warning.code for warning in lint.warnings] == (
        ["cruxible.claim_type.subject_kind_undeclared"]
        if declaration in {"absent", "retired"}
        else []
    )


def test_lint_keeps_an_accepted_description_on_an_edit(tmp_path: Path) -> None:
    from tests.test_authoring.test_authoring_preflight import _seed_claim_surface

    instance, owner = initialize_local(tmp_path)
    _seed_claim_surface(instance, owner)
    tree = instance.immutable_tree_at(instance.accepted_coordinate().git_oid)
    path = claim_type_path("project.work_item.status")
    accepted = parse_claim_type(tree[path], path=path)
    # The existing fixture is undescribed: an edit that supplies a description
    # quiets the warning, while a supplied null still requests one.
    for description in ("The work item's status.", None):
        lint = lint_claim_type_input(
            instance,
            ClaimTypeInputRecord(predicate=accepted.predicate, description=description),
            coordinate=instance.accepted_coordinate(),
        )
        assert any(w.code == "cruxible.claim_type.description_missing" for w in lint.warnings) == (
            description is None
        )
    # A new inferred field about the accepted SubjectKind needs no declaration.
    lint = lint_claim_type_input(
        instance,
        ClaimTypeInputRecord(
            predicate="project.work_item.summary", cardinality="one", description="A summary."
        ),
        coordinate=instance.accepted_coordinate(),
    )
    assert lint.warnings == ()


def test_lint_inherits_an_omitted_description_and_null_clears_it(tmp_path: Path) -> None:
    from tests.core_support._knowledge_loop_support import accept_proposal

    instance, owner = initialize_local(tmp_path)
    result = service_propose_playbill_claim_type_input(
        instance,
        input=ClaimTypeInputRecord.model_validate({**_MINIMAL, "description": "Price in cents."}),
        actor_id="owner",
        proposal_name="part-price",
        timestamp=TIMESTAMP,
    )
    accept_proposal(instance, owner, result.proposal)
    for record, missing in (
        ({"predicate": "catalog.part.price"}, False),
        ({"predicate": "catalog.part.price", "description": None}, True),
    ):
        lint = lint_claim_type_input(
            instance,
            ClaimTypeInputRecord.model_validate(record),
            coordinate=instance.accepted_coordinate(),
        )
        assert (
            any(w.code == "cruxible.claim_type.description_missing" for w in lint.warnings)
            == missing
        )
