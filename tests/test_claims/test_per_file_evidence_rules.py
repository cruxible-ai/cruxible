"""Evidence rules are for shaped contracts; workspace citations need no rule.

Maintainer ruling 2026-11-16 (coldkit-16, revised): the lowered default admits own
words and workspace file and section citations together; the short form is
``evidence: [<shaped contract>, ...]``; anticipated_source_ids, authored family
rules and newly added per-file rules refuse; a ClaimType already holding a
per-file or family rule stays editable.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from cruxible_client.contracts.authoring.models import (
    ChangeSetAuthoringPayload,
    ClaimTypeAuthoringPayload,
)
from cruxible_client.contracts.captures import foreign_source_capture_contract
from cruxible_client.contracts.claim_type_inputs import (
    ClaimTypeEvidenceRulesRequired,
    ClaimTypeFamilyRuleNotAuthored,
    ClaimTypePerFileEvidenceRule,
    ClaimTypeSourcesRetired,
)
from cruxible_client.contracts.claim_types import claim_type_path, render_claim_type
from cruxible_client.contracts.policies import (
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
)
from cruxible_core.authoring.lowering import (
    AuthoringLoweringError,
    _refuse_added_per_file_evidence_rules,
)
from cruxible_core.claims.claim_type_inputs import (
    ClaimTypeInputRecord,
    lint_claim_type_input,
    lower_claim_type_input,
)
from cruxible_core.claims.claim_type_migrations import resolve_claim_type_succession
from tests.core_support._support import initialize_local
from tests.support.claim_types import claim_type as build_claim_type


def refuse_new_workspace_rules(claim_type, tree) -> None:  # type: ignore[no-untyped-def]
    from cruxible_client.contracts.claim_type_inputs import (
        refuse_added_family_rules,
        refuse_added_per_file_rules,
    )
    from cruxible_client.contracts.claim_types import claim_type_path, parse_claim_type

    path = claim_type_path(claim_type.predicate)
    held = tree.get(path)
    prior = None if held is None else parse_claim_type(held, path=path).evidence_admission_policy
    refuse_added_per_file_rules(claim_type.predicate, claim_type.evidence_admission_policy, prior)
    refuse_added_family_rules(claim_type.predicate, claim_type.evidence_admission_policy, prior)


PREDICATE = "catalog.part.lead_time"
PAGE = foreign_source_capture_contract("quotes")
PER_FILE_RULE = {
    "rule_id": "supplier-quote",
    "claim_roles": ["observation"],
    "capture_contracts": ["cruxible.foreign-source.quotes"],
    "admission": "direct",
    "subject_binding": "exact_claim_subject",
}
_RECORD = {
    "predicate": PREDICATE,
    "allowed_subject_kinds": ["catalog.part"],
    "value": "int",
    "cardinality": "one",
    "permitted_roles": ["observation"],
}


def _held_tree() -> dict[str, bytes]:
    """An accepted ClaimType that already holds a per-file rule (from before the ruling)."""

    held = build_claim_type(
        predicate=PREDICATE,
        allowed_subject_kinds=("catalog.part",),
        value_type={"type": "integer"},
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
            rules=(
                ClaimEvidenceAdmissionRule(
                    rule_id="supplier-quote",
                    claim_roles=("observation",),
                    capture_contracts=(PAGE.identity.name,),
                    admission="direct",
                    subject_binding="exact_claim_subject",
                ),
            )
        ),
    )
    return {claim_type_path(PREDICATE): render_claim_type(held)}


def _rules(claim_type):  # type: ignore[no-untyped-def]
    return [
        (
            rule.rule_id,
            rule.claim_roles,
            rule.admission,
            tuple(item.target.name for item in rule.capture_contracts),
            rule.capture_contract_families,
        )
        for rule in claim_type.evidence_admission_policy.rules
    ]


def test_the_default_admits_own_words_and_workspace_citations_in_one_rule() -> None:
    lowered = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate({**_RECORD, "permitted_roles": ["normative"]}),
        tree={},
    )
    assert _rules(lowered) == [
        (
            "self",
            ("normative",),
            "direct",
            ("playbill.coordinator-self-source-v1",),
            ("procedure_output", "workspace_file"),
        )
    ]


def test_evidence_lists_shaped_contracts_for_the_fields_roles() -> None:
    lowered = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                **_RECORD,
                "permitted_roles": ["derivation", "observation"],
                "evidence": ["acme.quote"],
            }
        ),
        tree={},
    )
    assert _rules(lowered) == [
        ("derivation", ("derivation",), "derivational", ("acme.quote",), ()),
        ("evidence", ("observation",), "direct", ("acme.quote",), ()),
        (
            "self",
            ("observation",),
            "direct",
            ("playbill.coordinator-self-source-v1",),
            ("workspace_file",),
        ),
    ]
    # Explicit contract allowlists admit only the named contracts, never an
    # unrelated procedure_output contract by family.
    assert [
        rule.rule_id
        for rule in lowered.evidence_admission_policy.rules
        if "observation" in rule.claim_roles
        and rule.admits_source(
            identity="CaptureContract:acme.quote", logical_source=None, shape="procedure_output"
        )
    ] == ["evidence"]
    assert [
        rule.rule_id
        for rule in lowered.evidence_admission_policy.rules
        if "observation" in rule.claim_roles
        and rule.admits_source(
            identity="CaptureContract:acme.reduce.v2", logical_source=None, shape="procedure_output"
        )
    ] == []
    # captured: a shaped payload only, no own words, workspace citations, or
    # unnamed procedure_output contracts.
    captured = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate({**_RECORD, "evidence": ["acme.quote"]}), tree={}
    )
    assert captured.evidence_requirement == "captured"
    assert _rules(captured) == [("evidence", ("observation",), "direct", ("acme.quote",), ())]
    (rule,) = captured.evidence_admission_policy.rules
    assert rule.admits_source(
        identity="CaptureContract:acme.quote", logical_source=None, shape="foreign_span"
    )
    assert not rule.admits_source(
        identity="CaptureContract:acme.reduce.v2", logical_source=None, shape="procedure_output"
    )
    assert not rule.admits_source(
        identity="CaptureContract:acme.reduce.v2", logical_source=None, shape="http_response"
    )
    with pytest.raises(ClaimTypeEvidenceRulesRequired, match=r"evidence: \[<contract name>"):
        lower_claim_type_input(ClaimTypeInputRecord.model_validate(_RECORD), tree={})


def test_sdk_field_contracts_allowlist_excludes_unrelated_procedure_output() -> None:
    """Enforces dev.law/explicit-evidence-contracts-strict-admission on SDK Field(contracts=...)."""

    from typing import Annotated, ClassVar

    from cruxible_client import Field, Subject
    from cruxible_client.authoring.schema import subject_schema_inputs
    from cruxible_client.contracts.authoring.inputs import ClaimTypeInput

    class _Check(Subject):
        kind: ClassVar[str] = "assurance.check"
        slug: Annotated[str, Field(key=True)]
        verdict: Annotated[
            str | None,
            Field(role="observation", contracts=("assurance.run",)),
        ] = None

    members = subject_schema_inputs((_Check,))
    verdict_types = [
        item.claim_type
        for item in members
        if isinstance(item, ClaimTypeInput)
        and item.claim_type.predicate == "assurance.check.verdict"
    ]
    assert len(verdict_types) == 1
    lowered = verdict_types[0]
    assert _rules(lowered) == [("evidence", ("observation",), "direct", ("assurance.run",), ())]
    (rule,) = lowered.evidence_admission_policy.rules
    assert rule.admits_source(
        identity="CaptureContract:assurance.run", logical_source=None, shape="foreign_span"
    )
    assert not rule.admits_source(
        identity="CaptureContract:other.pipeline.derived.v1",
        logical_source=None,
        shape="procedure_output",
    )


def test_retired_and_conflicting_short_forms_refuse_naming_evidence() -> None:
    retired = ClaimTypeInputRecord.model_validate({**_RECORD, "anticipated_source_ids": ["quotes"]})
    with pytest.raises(ClaimTypeSourcesRetired) as caught:
        lower_claim_type_input(retired, tree={})
    assert caught.value.error_code == "cruxible.claim_type.sources_retired"
    assert "evidence: [<contract name>, ...]" in str(caught.value)
    assert caught.value.repair.hand_edit.target == "anticipated_source_ids"
    assert "evidence: [<contract name>, ...]" in caught.value.repair.hand_edit.required_change
    with pytest.raises(ValueError, match="not both"):
        ClaimTypeInputRecord.model_validate(
            {
                **_RECORD,
                "evidence": ["acme.quote"],
                "evidence_admission_policy": {"rules": [PER_FILE_RULE]},
            }
        )


def test_an_authored_family_rule_refuses_but_a_held_one_stays() -> None:
    family = {
        "rule_id": "files",
        "claim_roles": ["observation"],
        "capture_contract_families": ["workspace_file"],
        "admission": "direct",
        "subject_binding": "exact_claim_subject",
    }
    authored = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {**_RECORD, "evidence_admission_policy": {"rules": [family]}}
        ),
        tree={},
    )
    with pytest.raises(ClaimTypeFamilyRuleNotAuthored, match="needs no rule"):
        refuse_new_workspace_rules(authored, {})
    held = build_claim_type(
        predicate=PREDICATE,
        allowed_subject_kinds=("catalog.part",),
        value_type={"type": "integer"},
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
            rules=(ClaimEvidenceAdmissionRule.model_validate(family),)
        ),
    )
    held_tree = {claim_type_path(PREDICATE): render_claim_type(held)}
    edited = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate({"predicate": PREDICATE, "description": "Days."}),
        tree=held_tree,
    )
    refuse_new_workspace_rules(edited, held_tree)
    assert edited.evidence_admission_policy.rules[0].capture_contract_families == (
        "workspace_file",
    )


def test_a_new_rule_naming_a_per_file_contract_refuses_with_the_shaped_repair() -> None:
    record = ClaimTypeInputRecord.model_validate(
        {**_RECORD, "evidence_admission_policy": {"rules": [PER_FILE_RULE]}}
    )
    with pytest.raises(ClaimTypePerFileEvidenceRule) as caught:
        refuse_new_workspace_rules(lower_claim_type_input(record, tree={}), {})
    message = str(caught.value)
    assert message.startswith("cruxible.claim_type.per_file_evidence_rule:")
    assert "cruxible.foreign-source.quotes" in message
    assert "needs no rule" in message
    assert "evidence: [<contract name>, ...]" in message


def test_a_claim_type_already_holding_a_per_file_rule_stays_editable() -> None:
    tree = _held_tree()
    edited = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate({"predicate": PREDICATE, "description": "Days."}),
        tree=tree,
    )
    assert edited.description == "Days."
    refuse_new_workspace_rules(edited, tree)
    assert edited.evidence_admission_policy.rules[0].capture_contracts[0].target.name == (
        PAGE.identity.name
    )
    # The standalone migration road keeps it too.
    resolve_claim_type_succession(
        tree, ClaimTypeInputRecord.model_validate({"predicate": PREDICATE, "description": "D."})
    )
    # A second per-file contract added beside it is new, and refuses.
    second = {
        **PER_FILE_RULE,
        "rule_id": "z-other",
        "capture_contracts": ["cruxible.foreign-source.other"],
    }
    widened = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": PREDICATE,
                "evidence_admission_policy": {"rules": [PER_FILE_RULE, second]},
            }
        ),
        tree=tree,
    )
    with pytest.raises(ClaimTypePerFileEvidenceRule, match="foreign-source.other"):
        refuse_new_workspace_rules(widened, tree)


def test_authoring_refuses_a_change_set_member_newly_naming_one_and_keeps_a_held_one() -> None:
    held_tree = _held_tree()
    from cruxible_client.contracts.claim_types import parse_claim_type

    held = parse_claim_type(held_tree[claim_type_path(PREDICATE)], path=claim_type_path(PREDICATE))
    fresh = held.model_copy(
        update={
            "predicate": "catalog.part.price",
            "identity": held.identity.model_copy(update={"name": "catalog.part.price"}),
        }
    )
    payload = ChangeSetAuthoringPayload(
        rationale="Add a price field.", members=(ClaimTypeAuthoringPayload(claim_type=fresh),)
    )
    with pytest.raises(AuthoringLoweringError) as caught:
        _refuse_added_per_file_evidence_rules(payload, held_tree)
    assert caught.value.code == "cruxible.claim_type.per_file_evidence_rule"
    assert caught.value.offending_element == (
        "members[0].claim_type.evidence_admission_policy.rules[0].capture_contracts"
    )
    assert caught.value.repairs[0].replacement == {
        "drop_contract": "cruxible.foreign-source.quotes"
    }
    # The same ClaimType re-proposed unchanged over its accepted self passes.
    _refuse_added_per_file_evidence_rules(
        ChangeSetAuthoringPayload(
            rationale="Re-propose.", members=(ClaimTypeAuthoringPayload(claim_type=held),)
        ),
        held_tree,
    )


def test_the_source_intent_lint_proposes_no_per_source_rule(tmp_path: Path) -> None:
    instance, _owner = initialize_local(tmp_path)
    record = ClaimTypeInputRecord.model_validate({**_RECORD, "permitted_roles": ["normative"]})
    lint = lint_claim_type_input(
        instance,
        record,
        coordinate=instance.accepted_coordinate(),
        anticipated_source_ids=("quotes",),
    )
    codes = {item.code for item in lint.warnings}
    assert "cruxible.claim_type.anticipated_source_contract_omitted" not in codes
    assert not any(
        "foreign-source" in str(item.replacement_rule_fragment) for item in lint.warnings
    )


def test_vocabulary_export_says_a_short_form_policy_as_evidence() -> None:
    from cruxible_client.authoring.vocabulary_file import _minimal_input

    lowered = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate({**_RECORD, "evidence": ["acme.quote"]}), tree={}
    )
    minimal = _minimal_input(lowered)
    assert minimal.get("evidence") == ["acme.quote"]
    assert "evidence_admission_policy" not in minimal


def test_explicit_direct_own_words_rule_always_admits_workspace_file() -> None:
    """Wherever a newly authored non-captured ClaimType admits own words directly,
    lowering admits workspace_file on that same rule without widening shaped-contract
    or captured-only rules."""

    from cruxible_client.contracts.captures import COORDINATOR_SELF_SOURCE_CONTRACT_ID

    role_split = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": "sec.component.affected_by",
                "cardinality": "many",
                "permitted_roles": ["normative", "observation"],
                "default_role": "observation",
                "evidence_requirement": "self",
                "evidence_admission_policy": {
                    "rules": [
                        {
                            "rule_id": "osv",
                            "claim_roles": ["observation"],
                            "capture_contracts": ["sec.osv-matches"],
                            "admission": "direct",
                            "subject_binding": "exact_claim_subject",
                        },
                        {
                            "rule_id": "self",
                            "claim_roles": ["normative"],
                            "capture_contracts": ["cruxible.coordinator-self-source-v1"],
                            "admission": "direct",
                            "subject_binding": "exact_claim_subject",
                        },
                    ]
                },
            }
        ),
        tree={},
    )
    assert _rules(role_split) == [
        ("osv", ("observation",), "direct", ("sec.osv-matches",), ()),
        (
            "self",
            ("normative",),
            "direct",
            (COORDINATOR_SELF_SOURCE_CONTRACT_ID,),
            ("workspace_file",),
        ),
    ]
    refuse_new_workspace_rules(role_split, {})

    # Captured-only policies never gain workspace_file automatically.
    captured = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                **_RECORD,
                "evidence_requirement": "captured",
                "evidence_admission_policy": {
                    "rules": [
                        {
                            "rule_id": "shaped",
                            "claim_roles": ["observation"],
                            "capture_contracts": ["acme.quote"],
                            "admission": "direct",
                            "subject_binding": "exact_claim_subject",
                        }
                    ]
                },
            }
        ),
        tree={},
    )
    assert _rules(captured) == [("shaped", ("observation",), "direct", ("acme.quote",), ())]


def test_unrelated_edit_preserves_legacy_self_rule_while_policy_edit_normalizes_it() -> None:
    """An existing legacy ClaimType holding a self rule without workspace_file keeps
    its predecessor policy on unrelated edits (preserving inherited attribution), while
    an explicit policy change normalizes direct own-words rules to include workspace_file."""

    from cruxible_client.contracts.captures import COORDINATOR_SELF_SOURCE_CONTRACT_ID
    from cruxible_client.contracts.claim_type_inputs import (
        claim_type_input_defaults,
        lower_claim_type_input_with_attribution,
        validate_claim_type_authoring_origins,
    )
    from cruxible_client.contracts.claim_types import claim_type_digest

    legacy = build_claim_type(
        predicate=PREDICATE,
        allowed_subject_kinds=("catalog.part",),
        value_type={"type": "integer"},
        permitted_roles=("normative",),
        default_role="normative",
        evidence_requirement="self",
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
            rules=(
                ClaimEvidenceAdmissionRule(
                    rule_id="self",
                    claim_roles=("normative",),
                    capture_contracts=(COORDINATOR_SELF_SOURCE_CONTRACT_ID,),
                    admission="direct",
                    subject_binding="exact_claim_subject",
                ),
            )
        ),
    )
    legacy_tree = {claim_type_path(PREDICATE): render_claim_type(legacy)}

    # Description-only edit preserves the predecessor policy and valid inherited origin.
    desc_edit = ClaimTypeInputRecord.model_validate(
        {"predicate": PREDICATE, "description": "Days."}
    )
    edited, attr = lower_claim_type_input_with_attribution(desc_edit, tree=legacy_tree)
    assert edited.evidence_admission_policy == legacy.evidence_admission_policy
    assert attr["evidence_admission_policy"] == "inherited"
    validate_claim_type_authoring_origins(attr, before=legacy, after=edited, action="revised")
    expanded = claim_type_input_defaults(desc_edit, legacy)
    assert claim_type_digest(edited) == claim_type_digest(
        lower_claim_type_input(expanded, tree=legacy_tree)
    )

    # Editing evidence_admission_policy upgrades any direct own-words rule.
    policy_edit = ClaimTypeInputRecord.model_validate(
        {
            "predicate": PREDICATE,
            "evidence_admission_policy": {
                "rules": [
                    {
                        "rule_id": "own-words",
                        "claim_roles": ["normative"],
                        "capture_contracts": ["cruxible.coordinator-self-source-v1"],
                        "admission": "direct",
                        "subject_binding": "exact_claim_subject",
                    }
                ]
            },
        }
    )
    upgraded, up_attr = lower_claim_type_input_with_attribution(policy_edit, tree=legacy_tree)
    assert _rules(upgraded) == [
        (
            "own-words",
            ("normative",),
            "direct",
            (COORDINATOR_SELF_SOURCE_CONTRACT_ID,),
            ("workspace_file",),
        )
    ]
    validate_claim_type_authoring_origins(up_attr, before=legacy, after=upgraded, action="revised")
