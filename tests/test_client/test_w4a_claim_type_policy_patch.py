"""W4A-1 Part A tests: ClaimPolicy, recursive merge-patch, CLEAR, id guard, and slim stubs.

Covers ``dev.roadmap_item/sdk-claim-type-policy-patch`` and
``dev.law/claim-type-policy-patch-preserves-siblings`` plus gen-566 ergonomics:
- ``Field(policy=ClaimPolicy(...))`` and ``CLEAR`` public exports and validation
- Shared recursive merge-patch in ``claim_type_input_defaults()`` preserving omitted siblings
- Deterministic rejection of inherited ``self`` rules on ``evidence_requirement="captured"`` edits
- Byte-identical canonical ClaimType digest parity across SDK, vocabulary.yaml, and raw authoring
- ``SchemaDefinitionError`` on ``Field(...)`` constraints over built-in ``id``
- Slim ``cruxible stub`` omitting default ``kind: ClassVar[str]``, ``ClaimPolicy`` round-trip,
  and ``cruxible stub --out`` writing companion ``schema_types.py``.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Annotated, ClassVar, Literal

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

import cruxible_client
from cruxible_client import CLEAR, ClaimPolicy, Field, Ref, SchemaDefinitionError, Subject
from cruxible_client.authoring.schema import compile_subject_schema, subject_schema_inputs
from cruxible_client.authoring.schema_stub import render_schema_stub, write_schema_stub_to
from cruxible_client.authoring.sdk_types import Duration
from cruxible_client.authoring.vocabulary_file import lower_entry
from cruxible_client.contracts.authoring.inputs import ClaimTypeInput, ClaimTypeSuccessionInput
from cruxible_client.contracts.claim_type_inputs import (
    ClaimTypeEvidenceRulesRequired,
    ClaimTypeInputRecord,
    ClaimTypeInputValidationError,
    lower_claim_type_input,
)
from cruxible_client.contracts.claim_types import (
    ClaimAttestationConsequencePolicy,
    ClaimAttestationConsequenceRule,
    ClaimPrecedence,
    ClaimType,
    claim_type_digest,
    claim_type_path,
    render_claim_type,
)
from cruxible_client.contracts.orient import OrientSubjectKind
from cruxible_client.contracts.policies import (
    ClaimAdmissionPolicy,
    CorroborationRequirement,
    FreezeRequirement,
)
from cruxible_client.contracts.vocabulary_file import VocabularyField

WaiverStatus = Literal["active", "revoked"]

_QUERY_DIGEST = "sha256:" + "a" * 64
_CORROBORATION = CorroborationRequirement(
    requirement_id="corrob_ticket",
    query_definition_digest=_QUERY_DIGEST,
    min_count=1,
)
_FREEZE = FreezeRequirement(
    requirement_id="freeze_closed",
    while_predicate="waiver.status",
    while_values=("revoked",),
    frozen_predicates=("waiver.status",),
)
_CONSEQUENCE_POLICY = ClaimAttestationConsequencePolicy(
    rules=(
        ClaimAttestationConsequenceRule(
            rule_id="esc_contradict",
            stance="contradict",
            minimum_independent_control_components=2,
        ),
    )
)


def _rich_predecessor() -> ClaimType:
    """Build a predecessor ClaimType populated across every policy family."""
    rec = ClaimTypeInputRecord.model_validate(
        {
            "predicate": "waiver.status",
            "cardinality": "one",
            "allowed_subject_kinds": ["waiver"],
            "value": {"kind": "enum", "members": ["active", "revoked"]},
            "description": "Governed waiver status.",
            "default_role": "normative",
            "permitted_roles": ["derivation", "normative", "observation"],
            "evidence_requirement": "captured",
            "revision_evidence": "accumulate",
            "evidence": ["waiver.ticket"],
            "evidence_freshness": {"stale_after": "P7D"},
            "unsure_hold_for": "PT12H",
            "precedence": {
                "roles": ["observation", "normative", "derivation"],
                "revisable_by_procedures": ["derivation"],
            },
            "resolution_policy": {
                "cardinality": "one",
                "eligible_verdicts": ["supported", "uncovered"],
                "required_basis_kinds": ["direct"],
                "require_current": False,
                "selector": "only_contender",
                "conflict_result": "refuse",
            },
            "admission_policy": {
                "corroboration_requirements": [_CORROBORATION.model_dump(mode="json")],
                "freeze_requirements": [_FREEZE.model_dump(mode="json")],
            },
            "attestation_consequence_policy": _CONSEQUENCE_POLICY.model_dump(mode="json"),
            "requires_complete_input": ["active"],
            "incomplete_fallback": "revoked",
            "canonical_form": ["nfc", "trim"],
            "referent_sensitivity": "shell",
        }
    )
    return lower_claim_type_input(rec, tree={})


def test_claim_policy_and_clear_are_exported_at_top_level() -> None:
    assert cruxible_client.ClaimPolicy is ClaimPolicy
    assert cruxible_client.CLEAR is CLEAR
    assert "ClaimPolicy" in cruxible_client.__all__
    assert "CLEAR" in cruxible_client.__all__
    assert repr(CLEAR) == "CLEAR"
    assert bool(CLEAR) is False


def test_recursive_merge_patch_preserves_all_nested_policy_siblings() -> None:
    """dev.law/claim-type-policy-patch-preserves-siblings across all nested policy families."""
    prior = _rich_predecessor()
    tree = {claim_type_path(prior.predicate): render_claim_type(prior)}

    # 1. Patch only resolution_policy.conflict_result -> preserves all resolution & outer siblings.
    res_edited = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {"predicate": prior.predicate, "resolution_policy": {"conflict_result": "unresolved"}}
        ),
        tree=tree,
    )
    assert res_edited.resolution_policy.conflict_result == "unresolved"
    assert res_edited.resolution_policy.eligible_verdicts == ("supported", "uncovered")
    assert res_edited.resolution_policy.required_basis_kinds == ("direct",)
    assert res_edited.resolution_policy.require_current is False
    assert res_edited.resolution_policy.selector == "only_contender"
    assert res_edited.precedence == prior.precedence
    assert res_edited.admission_policy == prior.admission_policy
    assert res_edited.attestation_consequence_policy == prior.attestation_consequence_policy
    assert res_edited.evidence_freshness == prior.evidence_freshness
    assert res_edited.unsure_hold_for == prior.unsure_hold_for
    assert res_edited.evidence_admission_policy == prior.evidence_admission_policy

    # 2. Patch only precedence.revisable_by_procedures -> preserves custom precedence.roles.
    prec_edited = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": prior.predicate,
                "precedence": {"revisable_by_procedures": ["normative", "derivation"]},
            }
        ),
        tree=tree,
    )
    assert prec_edited.precedence.roles == ("observation", "normative", "derivation")
    assert prec_edited.precedence.revisable_by_procedures == ("normative", "derivation")
    assert prec_edited.resolution_policy == prior.resolution_policy
    assert prec_edited.admission_policy == prior.admission_policy

    # 3. Patch only precedence.roles -> preserves custom precedence.revisable_by_procedures.
    prec_roles_edited = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": prior.predicate,
                "precedence": {"roles": ["normative", "observation", "derivation"]},
            }
        ),
        tree=tree,
    )
    assert prec_roles_edited.precedence.roles == ("normative", "observation", "derivation")
    assert prec_roles_edited.precedence.revisable_by_procedures == ("derivation",)

    # 4. Patch only admission_policy.freeze_requirements -> preserves corroboration_requirements.
    adm_edited = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {"predicate": prior.predicate, "admission_policy": {"freeze_requirements": []}}
        ),
        tree=tree,
    )
    assert adm_edited.admission_policy.freeze_requirements == ()
    assert adm_edited.admission_policy.corroboration_requirements == (_CORROBORATION,)
    assert adm_edited.resolution_policy == prior.resolution_policy
    assert adm_edited.attestation_consequence_policy == prior.attestation_consequence_policy

    # 5. Patch only evidence_freshness -> preserves attestation_consequence_policy & all siblings.
    fresh_edited = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {"predicate": prior.predicate, "evidence_freshness": {"stale_after": "P1D"}}
        ),
        tree=tree,
    )
    assert fresh_edited.evidence_freshness is not None
    assert fresh_edited.evidence_freshness.stale_after.microseconds == 86_400_000_000
    assert fresh_edited.attestation_consequence_policy == prior.attestation_consequence_policy
    assert fresh_edited.resolution_policy == prior.resolution_policy
    assert fresh_edited.precedence == prior.precedence
    assert fresh_edited.admission_policy == prior.admission_policy
    assert fresh_edited.description == prior.description


def test_sdk_vocabulary_yaml_and_raw_authoring_produce_byte_identical_digests() -> None:
    """SDK tx.schema, CLI vocabulary.yaml, and raw authoring share one merge-patch engine."""
    prior = _rich_predecessor()
    tree = {claim_type_path(prior.predicate): render_claim_type(prior)}

    # Scenario A: tighten freshness + flip conflict_result + patch precedence sibling + clear hold.
    class WaiverEdit(Subject):
        kind: ClassVar[str] = "waiver"
        status: Annotated[
            WaiverStatus | None,
            Field(
                policy=ClaimPolicy(
                    evidence_stale_after="P1D",
                    conflict_result="unresolved",
                    precedence={"revisable_by_procedures": ("normative", "derivation")},
                    unsure_hold_for=CLEAR,
                    freeze_requirements=CLEAR,
                )
            ),
        ] = None

    sdk_members = subject_schema_inputs(
        [WaiverEdit],
        existing_kinds={"waiver": True},
        existing_claim_types={prior.predicate: prior},
    )
    assert len(sdk_members) == 1
    assert isinstance(sdk_members[0], ClaimTypeSuccessionInput)
    sdk_ct = sdk_members[0].successor

    yaml_entry = VocabularyField.model_validate(
        {
            "evidence_freshness": {"stale_after": "P1D"},
            "resolution_policy": {"conflict_result": "unresolved"},
            "precedence": {"revisable_by_procedures": ["normative", "derivation"]},
            "unsure_hold_for": None,
            "admission_policy": {"freeze_requirements": None},
        }
    )
    yaml_ct = lower_entry(prior.predicate, yaml_entry, prior)

    raw_ct = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": prior.predicate,
                "evidence_freshness": {"stale_after": "P1D"},
                "resolution_policy": {"conflict_result": "unresolved"},
                "precedence": {"revisable_by_procedures": ["normative", "derivation"]},
                "unsure_hold_for": None,
                "admission_policy": {"freeze_requirements": None},
            }
        ),
        tree=tree,
    )

    assert render_claim_type(sdk_ct) == render_claim_type(yaml_ct) == render_claim_type(raw_ct)
    assert claim_type_digest(sdk_ct) == claim_type_digest(yaml_ct) == claim_type_digest(raw_ct)
    # Preserved siblings confirmed on all three.
    assert sdk_ct.resolution_policy.eligible_verdicts == ("supported", "uncovered")
    assert sdk_ct.resolution_policy.require_current is False
    assert sdk_ct.precedence.roles == ("observation", "normative", "derivation")
    assert sdk_ct.admission_policy.corroboration_requirements == (_CORROBORATION,)
    assert sdk_ct.admission_policy.freeze_requirements == ()
    assert sdk_ct.attestation_consequence_policy == prior.attestation_consequence_policy
    assert sdk_ct.unsure_hold_for is None
    assert sdk_ct.evidence_freshness is not None
    assert sdk_ct.evidence_freshness.stale_after.microseconds == 86_400_000_000


def test_clear_clears_valid_fields_and_refuses_required_fields() -> None:
    prior = _rich_predecessor()

    # Valid CLEARs on clearable fields preserve all siblings.
    class WaiverClear(Subject):
        kind: ClassVar[str] = "waiver"
        status: Annotated[
            WaiverStatus | None,
            Field(
                policy=ClaimPolicy(
                    evidence_stale_after=CLEAR,
                    attestation_consequence_policy=CLEAR,
                    unsure_hold_for=CLEAR,
                    default_role=CLEAR,
                    incomplete_fallback=CLEAR,
                    requires_complete_input=CLEAR,
                    required_basis_kinds=CLEAR,
                    corroboration_requirements=CLEAR,
                    canonical_form=CLEAR,
                )
            ),
        ] = None

    members = subject_schema_inputs(
        [WaiverClear],
        existing_kinds={"waiver": True},
        existing_claim_types={prior.predicate: prior},
    )
    assert len(members) == 1 and isinstance(members[0], ClaimTypeSuccessionInput)
    cleared = members[0].successor
    assert cleared.evidence_freshness is None
    assert cleared.attestation_consequence_policy is None
    assert cleared.unsure_hold_for is None
    assert cleared.default_role is None
    assert cleared.incomplete_fallback is None
    assert cleared.requires_complete_input == ()
    assert cleared.resolution_policy.required_basis_kinds == ()
    assert cleared.admission_policy.corroboration_requirements == ()
    assert cleared.canonical_form == ()
    # Untouched siblings stayed intact!
    assert cleared.resolution_policy.conflict_result == "refuse"
    assert cleared.resolution_policy.eligible_verdicts == ("supported", "uncovered")
    assert cleared.admission_policy.freeze_requirements == (_FREEZE,)
    assert cleared.precedence == prior.precedence

    # Non-clearable fields refuse CLEAR / None cleanly at ClaimPolicy construction.
    non_clearable_kwargs: list[dict[str, object]] = [
        {"evidence_requirement": CLEAR},
        {"revision_evidence": CLEAR},
        {"conflict_result": CLEAR},
        {"eligible_verdicts": CLEAR},
        {"require_current": CLEAR},
        {"selector": CLEAR},
        {"resolution_policy": CLEAR},
        {"resolution_policy": {"conflict_result": CLEAR}},
        {"resolution_policy": {"require_current": None}},
        {"precedence": CLEAR},
        {"precedence": {"roles": CLEAR}},
        {"precedence": {"revisable_by_procedures": None}},
        {"admission_policy": CLEAR},
        {"evidence_admission_policy": CLEAR},
        {"permitted_roles": CLEAR},
        {"referent_sensitivity": CLEAR},
        {"contracts": CLEAR},
    ]
    for kwargs in non_clearable_kwargs:
        with pytest.raises(SchemaDefinitionError, match="cannot be cleared"):
            ClaimPolicy(**kwargs)  # type: ignore[arg-type]

    # Raw ClaimTypeInputRecord also refuses null on required / non-clearable nested fields.
    raw_bad_nulls: list[dict[str, object]] = [
        {"predicate": "waiver.status", "value": None},
        {"predicate": "waiver.status", "precedence": None},
        {"predicate": "waiver.status", "precedence": {"roles": None}},
        {"predicate": "waiver.status", "precedence": {"revisable_by_procedures": None}},
        {"predicate": "waiver.status", "resolution_policy": {"conflict_result": None}},
        {"predicate": "waiver.status", "resolution_policy": {"require_current": None}},
        {"predicate": "waiver.status", "resolution_policy": {"eligible_verdicts": None}},
    ]
    for raw in raw_bad_nulls:
        with pytest.raises(
            (ValidationError, ClaimTypeInputValidationError), match="cannot be null"
        ):
            ClaimTypeInputRecord.model_validate(raw)


def test_edit_to_captured_rejects_inherited_self_rules_and_accepts_contracts() -> None:
    """Switching evidence_requirement to 'captured' refuses inherited self/own-words rules."""
    # Predecessor 1: default self ClaimType (inherits rule_id="self").
    self_prior = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": "waiver.status",
                "cardinality": "one",
                "value": "enum[active, revoked]",
            }
        ),
        tree={},
    )
    self_tree = {claim_type_path(self_prior.predicate): render_claim_type(self_prior)}

    # Editing to captured without naming contracts / evidence_admission_policy refuses!
    with pytest.raises(ClaimTypeEvidenceRulesRequired, match="self/own-words"):
        lower_claim_type_input(
            ClaimTypeInputRecord.model_validate(
                {"predicate": self_prior.predicate, "evidence_requirement": "captured"}
            ),
            tree=self_tree,
        )

    # Same refusal via SDK ClaimPolicy.
    class WaiverBadCaptured(Subject):
        kind: ClassVar[str] = "waiver"
        status: Annotated[
            WaiverStatus | None,
            Field(policy=ClaimPolicy(evidence_requirement="captured")),
        ] = None

    with pytest.raises(ClaimTypeEvidenceRulesRequired, match="self/own-words"):
        subject_schema_inputs(
            [WaiverBadCaptured],
            existing_kinds={"waiver": True},
            existing_claim_types={self_prior.predicate: self_prior},
        )

    # Predecessor 2: self ClaimType that also holds a shaped contract ("self" + "evidence").
    mixed_prior = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": "waiver.status",
                "cardinality": "one",
                "value": "enum[active, revoked]",
                "evidence_requirement": "self",
                "evidence": ["waiver.ticket"],
            }
        ),
        tree={},
    )
    mixed_tree = {claim_type_path(mixed_prior.predicate): render_claim_type(mixed_prior)}
    with pytest.raises(ClaimTypeEvidenceRulesRequired, match="self/own-words"):
        lower_claim_type_input(
            ClaimTypeInputRecord.model_validate(
                {"predicate": mixed_prior.predicate, "evidence_requirement": "captured"}
            ),
            tree=mixed_tree,
        )

    # Predecessor 3: none ClaimType with required_basis_kinds=["origin_only"] + custom rule.
    origin_prior = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": "waiver.status",
                "cardinality": "one",
                "value": "enum[active, revoked]",
                "evidence_requirement": "none",
                "evidence_admission_policy": {
                    "rules": [
                        {
                            "rule_id": "ticket",
                            "claim_roles": ["normative"],
                            "capture_contracts": ["waiver.ticket"],
                            "admission": "direct",
                            "subject_binding": "exact_claim_subject",
                        }
                    ]
                },
                "resolution_policy": {"required_basis_kinds": ["origin_only"]},
            }
        ),
        tree={},
    )
    origin_tree = {claim_type_path(origin_prior.predicate): render_claim_type(origin_prior)}
    with pytest.raises(ClaimTypeEvidenceRulesRequired, match="origin_only"):
        lower_claim_type_input(
            ClaimTypeInputRecord.model_validate(
                {"predicate": origin_prior.predicate, "evidence_requirement": "captured"}
            ),
            tree=origin_tree,
        )

    # Supplying contracts= replaces the self rule cleanly and succeeds.
    class WaiverGoodCaptured(Subject):
        kind: ClassVar[str] = "waiver"
        status: Annotated[
            WaiverStatus | None,
            Field(
                policy=ClaimPolicy(
                    evidence_requirement="captured",
                    contracts=("waiver.ticket",),
                    evidence_stale_after="P7D",
                )
            ),
        ] = None

    ok_members = subject_schema_inputs(
        [WaiverGoodCaptured],
        existing_kinds={"waiver": True},
        existing_claim_types={self_prior.predicate: self_prior},
    )
    assert len(ok_members) == 1 and isinstance(ok_members[0], ClaimTypeSuccessionInput)
    ok_ct = ok_members[0].successor
    assert ok_ct.evidence_requirement == "captured"
    assert [r.rule_id for r in ok_ct.evidence_admission_policy.rules] == ["evidence"]

    # Editing an ALREADY-captured ClaimType (no self rule) preserves its evidence policy cleanly.
    ok_tree = {claim_type_path(ok_ct.predicate): render_claim_type(ok_ct)}
    sibling_edit = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": ok_ct.predicate,
                "evidence_requirement": "captured",
                "resolution_policy": {"conflict_result": "refuse"},
            }
        ),
        tree=ok_tree,
    )
    assert sibling_edit.evidence_admission_policy == ok_ct.evidence_admission_policy
    assert sibling_edit.resolution_policy.conflict_result == "refuse"


def test_new_claim_type_partial_nested_policy_applies_canonical_defaults() -> None:
    """Partial resolution_policy / precedence / admission_policy on new ClaimTypes fill defaults."""

    class Waiver(Subject):
        status: Annotated[
            WaiverStatus | None,
            Field(
                policy=ClaimPolicy(
                    evidence_requirement="captured",
                    contracts=("waiver.ticket",),
                    evidence_stale_after=timedelta(days=7),
                    unsure_hold_for=Duration.hours(count=6),
                    conflict_result="refuse",
                    precedence=ClaimPrecedence(revisable_by_procedures=("derivation",)),
                    freeze_requirements=(_FREEZE,),
                )
            ),
        ] = None

    members = subject_schema_inputs([Waiver])
    by_pred = {
        m.claim_type.predicate: m.claim_type for m in members if isinstance(m, ClaimTypeInput)
    }
    ct = by_pred["waiver.status"]
    assert ct.evidence_requirement == "captured"
    assert ct.evidence_freshness is not None
    assert ct.evidence_freshness.stale_after.microseconds == 7 * 86_400_000_000
    assert ct.unsure_hold_for is not None
    assert ct.unsure_hold_for.microseconds == 6 * 3_600_000_000
    assert ct.resolution_policy.conflict_result == "refuse"
    assert ct.resolution_policy.eligible_verdicts == ("supported",)
    assert ct.resolution_policy.require_current is True
    assert ct.resolution_policy.selector == "only_contender"
    assert ct.precedence.roles == ("normative", "observation", "derivation")
    assert ct.precedence.revisable_by_procedures == ("derivation",)
    assert ct.admission_policy.corroboration_requirements == ()
    assert ct.admission_policy.freeze_requirements == (_FREEZE,)


def test_field_policy_overlap_and_merge_behavior() -> None:
    with pytest.raises(SchemaDefinitionError, match="cannot specify both role="):
        Field(role="normative", policy=ClaimPolicy(default_role="observation"))
    with pytest.raises(SchemaDefinitionError, match="cannot specify both evidence="):
        Field(evidence="self", policy=ClaimPolicy(evidence_requirement="captured"))
    with pytest.raises(SchemaDefinitionError, match="cannot combine evidence_stale_after"):
        ClaimPolicy(evidence_stale_after="P7D", evidence_freshness={"stale_after": "P1D"})
    with pytest.raises(SchemaDefinitionError, match="cannot specify both conflict_result"):
        ClaimPolicy(conflict_result="refuse", resolution_policy={"conflict_result": "unresolved"})

    # Merging Annotated Field(policy=...) + default Field(policy=...) combines nested policies.
    class Merged(Subject):
        status: Annotated[
            WaiverStatus | None,
            Field(policy=ClaimPolicy(conflict_result="refuse", evidence_stale_after="P7D")),
        ] = Field(policy=ClaimPolicy(evidence_stale_after="P1D", require_current=False))

    members = subject_schema_inputs([Merged])
    ct = next(
        m.claim_type
        for m in members
        if isinstance(m, ClaimTypeInput) and m.claim_type.predicate == "merged.status"
    )
    assert ct.resolution_policy.conflict_result == "refuse"
    assert ct.resolution_policy.require_current is False
    assert ct.evidence_freshness is not None
    assert ct.evidence_freshness.stale_after.microseconds == 86_400_000_000


def test_field_on_builtin_id_raises_schema_definition_error() -> None:
    """Gen-566 polish: declaring Field(...) on built-in `id` refuses loudly."""
    with pytest.raises(SchemaDefinitionError, match=r"built-in 'id'"):

        class BadAnnotatedId(Subject):
            id: Annotated[str, Field(key=True)]
            name: str

    with pytest.raises(SchemaDefinitionError, match=r"built-in 'id'"):

        class BadDefaultFieldId(Subject):
            id: str = Field(max_len=32)
            name: str

    with pytest.raises(SchemaDefinitionError, match=r"built-in 'id'"):

        class BadPolicyId(Subject):
            id: Annotated[str, Field(policy=ClaimPolicy(conflict_result="refuse"))] = ""
            name: str

    IdAlias = Annotated[str, Field(min_len=3)]

    class BadAliasedId(Subject):
        id: IdAlias
        name: str

    with pytest.raises(SchemaDefinitionError, match=r"built-in 'id'"):
        BadAliasedId.subject_fields(localns={"IdAlias": IdAlias})

    # Plain `id: str = ""` (no Field constraints) remains permitted.
    class PlainId(Subject):
        id: str = ""
        name: str

    assert "name" in PlainId.subject_fields()
    assert "id" not in PlainId.subject_fields()


def test_slim_stub_omits_default_kind_round_trips_claim_policy_and_writes_companion(
    tmp_path: Path,
) -> None:
    """Gen-566 polish: slim kind, ClaimPolicy round-trip, and --out companion schema_types.py."""

    class Maintainer(Subject):
        handle: Annotated[str, Field(key=True)]

    class ReleaseDecision(Subject):
        status: Annotated[Literal["ship", "block_release"] | None, Field(role="normative")] = None

    class DottedWaiver(Subject):
        kind: ClassVar[str] = "sec.waiver"
        status: Annotated[
            WaiverStatus | None,
            Field(
                policy=ClaimPolicy(
                    evidence_requirement="captured",
                    contracts=("waiver.ticket",),
                    evidence_stale_after="P7D",
                    unsure_hold_for="PT12H",
                    conflict_result="refuse",
                    eligible_verdicts=("supported", "uncovered"),
                    require_current=False,
                    precedence={"revisable_by_procedures": ("derivation",)},
                    freeze_requirements=(_FREEZE,),
                    attestation_consequence_policy=_CONSEQUENCE_POLICY,
                )
            ),
        ] = None
        reviewers: list[Ref[Maintainer]] = []

    members = subject_schema_inputs([Maintainer, ReleaseDecision, DottedWaiver])
    sks = [
        OrientSubjectKind(kind=m.name, rule="minted" if m.minted else "keys", keys=m.keys)
        for m in members
        if m.kind == "subject_kind"
    ]
    cts = {m.claim_type.predicate: m.claim_type for m in members if isinstance(m, ClaimTypeInput)}

    rendered = render_schema_stub(
        [ct.model_dump(mode="json") for ct in cts.values()],
        subject_kinds=sks,
    )
    assert rendered.types_text is not None

    # Default snake_case kinds omit redundant `kind: ClassVar[str]`.
    assert 'kind: ClassVar[str] = "maintainer"' not in rendered
    assert 'kind: ClassVar[str] = "release_decision"' not in rendered
    # Dotted non-default kind retains explicit `kind: ClassVar[str]`.
    assert 'kind: ClassVar[str] = "sec.waiver"' in rendered
    # ClaimPolicy is imported and emitted with human ISO duration.
    assert "ClaimPolicy" in rendered
    assert 'evidence_stale_after="P7D"' in rendered
    assert 'conflict_result="refuse"' in rendered

    # write_schema_stub_to writes both schema.py and companion schema_types.py.
    out_file = tmp_path / "exported" / "schema.py"
    written_schema, written_types = write_schema_stub_to(out_file, rendered)
    assert written_schema == out_file
    assert written_types == tmp_path / "exported" / "schema_types.py"
    assert written_schema.read_text(encoding="utf-8") == str(rendered)
    assert written_types.read_text(encoding="utf-8") == rendered.types_text

    # Re-importing the generated stub and re-applying produces ZERO diffs.
    ns: dict[str, object] = {}
    exec(compile(rendered, str(out_file), "exec"), ns)
    stub_models = [ns["Maintainer"], ns["ReleaseDecision"], ns["Waiver"]]
    assert all(isinstance(m, type) and issubclass(m, Subject) for m in stub_models)
    reapplied = subject_schema_inputs(
        stub_models,  # type: ignore[arg-type]
        existing_kinds={sk.kind: sk for sk in sks},
        existing_claim_types=cts,
    )
    assert reapplied == []


def test_cli_world_stub_out_writes_companion_schema_types(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`cruxible stub --out <path>` writes companion `schema_types.py` alongside `<path>`."""
    from cruxible_core.cli.commands import playbill as playbill_commands
    from cruxible_core.cli.main import cli

    ct = _rich_predecessor()
    stub = render_schema_stub(
        [ct.model_dump(mode="json")],
        subject_kinds=[OrientSubjectKind(kind="waiver", rule="keys", keys=("waiver.id",))],
    )
    assert stub.types_text is not None

    monkeypatch.setattr(playbill_commands, "_server_call", lambda _fn, **_kw: stub)
    out_path = tmp_path / "out_dir" / "schema.py"
    result = CliRunner().invoke(cli, ["stub", "--out", str(out_path)])
    assert result.exit_code == 0, result.output
    assert out_path.is_file()
    companion = out_path.parent / "schema_types.py"
    assert companion.is_file()
    assert out_path.read_text(encoding="utf-8") == str(stub)
    assert companion.read_text(encoding="utf-8") == stub.types_text
    assert "schema_types.py" in result.output


def test_historical_4_role_precedence_edit_preserves_roles_when_patching_revisable() -> None:
    """Editing revisable_by_procedures on a historical 4-role ClaimType keeps historical roles."""
    from tests.support.claim_types import claim_type as build_claim_type

    historical = build_claim_type(
        predicate="legacy.item.status",
        allowed_subject_kinds=["legacy.item"],
        permitted_roles=["derivation", "normative", "observation"],
        precedence=ClaimPrecedence(
            roles=("normative", "environment_binding", "observation", "derivation"),
            revisable_by_procedures=("environment_binding", "observation", "derivation"),
        ),
    )
    tree = {claim_type_path(historical.predicate): render_claim_type(historical)}

    edited = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": historical.predicate,
                "precedence": {"revisable_by_procedures": ["derivation"]},
            }
        ),
        tree=tree,
    )
    assert edited.precedence.roles == (
        "normative",
        "environment_binding",
        "observation",
        "derivation",
    )
    assert edited.precedence.revisable_by_procedures == ("derivation",)


def test_h1_cardinality_edit_preserves_resolution_siblings_across_three_surfaces() -> None:
    """H1: one<->many edits preserve siblings with identical digests across SDK, YAML, and raw."""
    prior = _rich_predecessor()
    assert prior.cardinality == "one"
    assert prior.resolution_policy.conflict_result == "refuse"
    assert prior.resolution_policy.require_current is False
    assert prior.resolution_policy.required_basis_kinds == ("direct",)
    assert prior.resolution_policy.eligible_verdicts == ("supported", "uncovered")
    tree = {claim_type_path(prior.predicate): render_claim_type(prior)}

    # 1. SDK: change only cardinality one -> many
    class WaiverMany(Subject):
        kind: ClassVar[str] = "waiver"
        status: list[WaiverStatus] = []

    sdk_members = subject_schema_inputs(
        [WaiverMany],
        existing_kinds={"waiver": True},
        existing_claim_types={prior.predicate: prior},
    )
    assert len(sdk_members) == 1 and isinstance(sdk_members[0], ClaimTypeSuccessionInput)
    ct_sdk = sdk_members[0].successor

    # 2. Strict YAML: many: true (no resolution_policy stated)
    yaml_entry = VocabularyField.model_validate({"many": True})
    ct_yaml = lower_entry(prior.predicate, yaml_entry, prior)

    # 3. Raw authoring: cardinality="many"
    ct_raw = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate({"predicate": prior.predicate, "cardinality": "many"}),
        tree=tree,
    )

    assert claim_type_digest(ct_sdk) == claim_type_digest(ct_yaml) == claim_type_digest(ct_raw)
    assert ct_sdk.cardinality == "many"
    assert ct_sdk.resolution_policy.cardinality == "many"
    assert ct_sdk.resolution_policy.selector == "all"
    # All non-cardinality/selector siblings preserved identically!
    assert ct_sdk.resolution_policy.conflict_result == "refuse"
    assert ct_sdk.resolution_policy.require_current is False
    assert ct_sdk.resolution_policy.required_basis_kinds == ("direct",)
    assert ct_sdk.resolution_policy.eligible_verdicts == ("supported", "uncovered")

    # Partial resolution_policy in YAML alongside many: true merges cleanly instead of refusing!
    yaml_partial = VocabularyField.model_validate(
        {"many": True, "resolution_policy": {"conflict_result": "unresolved"}}
    )
    ct_yaml_partial = lower_entry(prior.predicate, yaml_partial, prior)
    assert ct_yaml_partial.cardinality == "many"
    assert ct_yaml_partial.resolution_policy.selector == "all"
    assert ct_yaml_partial.resolution_policy.conflict_result == "unresolved"
    assert ct_yaml_partial.resolution_policy.require_current is False
    assert ct_yaml_partial.resolution_policy.required_basis_kinds == ("direct",)

    # Reverse direction: many -> one produces identical digest & preserves siblings across all 3.
    many_tree = {claim_type_path(ct_sdk.predicate): render_claim_type(ct_sdk)}

    class WaiverOne(Subject):
        kind: ClassVar[str] = "waiver"
        status: WaiverStatus | None = None

    sdk_back = subject_schema_inputs(
        [WaiverOne],
        existing_kinds={"waiver": True},
        existing_claim_types={ct_sdk.predicate: ct_sdk},
    )
    assert len(sdk_back) == 1 and isinstance(sdk_back[0], ClaimTypeSuccessionInput)
    ct_back_sdk = sdk_back[0].successor
    ct_back_yaml = lower_entry(
        prior.predicate, VocabularyField.model_validate({"many": False}), ct_sdk
    )
    ct_back_raw = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate({"predicate": prior.predicate, "cardinality": "one"}),
        tree=many_tree,
    )
    assert (
        claim_type_digest(ct_back_sdk)
        == claim_type_digest(ct_back_yaml)
        == claim_type_digest(ct_back_raw)
    )
    assert ct_back_sdk.resolution_policy.selector == "only_contender"
    assert ct_back_sdk.resolution_policy.conflict_result == "refuse"
    assert ct_back_sdk.resolution_policy.require_current is False


def test_h2_captured_edit_rejects_inherited_origin_only_even_with_contracts() -> None:
    """H2: switching none -> captured with contracts still refuses inherited origin_only basis."""
    prior_none = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": "waiver.note_flag",
                "cardinality": "one",
                "allowed_subject_kinds": ["waiver"],
                "value": {"kind": "string"},
                "evidence_requirement": "none",
                "resolution_policy": {"required_basis_kinds": ["origin_only"]},
            }
        ),
        tree={},
    )
    tree = {claim_type_path(prior_none.predicate): render_claim_type(prior_none)}

    # SDK with contracts supplied -> STILL refuses inherited origin_only!
    class WaiverNoteCaptured(Subject):
        kind: ClassVar[str] = "waiver"
        note_flag: Annotated[
            str | None,
            Field(
                policy=ClaimPolicy(
                    evidence_requirement="captured",
                    contracts=("waiver.ticket",),
                )
            ),
        ] = None

    with pytest.raises(ClaimTypeEvidenceRulesRequired, match="origin_only"):
        subject_schema_inputs(
            [WaiverNoteCaptured],
            existing_kinds={"waiver": True},
            existing_claim_types={prior_none.predicate: prior_none},
        )

    # YAML with evidence contracts supplied -> STILL refuses inherited origin_only!
    yaml_entry = VocabularyField.model_validate(
        {"evidence_requirement": "captured", "evidence": ["waiver.ticket"]}
    )
    with pytest.raises(ClaimTypeEvidenceRulesRequired, match="origin_only"):
        lower_entry(prior_none.predicate, yaml_entry, prior_none)

    # Raw with evidence contracts supplied -> STILL refuses inherited origin_only!
    with pytest.raises(ClaimTypeEvidenceRulesRequired, match="origin_only"):
        lower_claim_type_input(
            ClaimTypeInputRecord.model_validate(
                {
                    "predicate": prior_none.predicate,
                    "evidence_requirement": "captured",
                    "evidence": ["waiver.ticket"],
                }
            ),
            tree=tree,
        )

    # Clearing required_basis_kinds alongside captured + contracts succeeds across all 3!
    class WaiverNoteCapturedFixed(Subject):
        kind: ClassVar[str] = "waiver"
        note_flag: Annotated[
            str | None,
            Field(
                policy=ClaimPolicy(
                    evidence_requirement="captured",
                    contracts=("waiver.ticket",),
                    required_basis_kinds=CLEAR,
                )
            ),
        ] = None

    fixed_sdk = subject_schema_inputs(
        [WaiverNoteCapturedFixed],
        existing_kinds={"waiver": True},
        existing_claim_types={prior_none.predicate: prior_none},
    )
    assert len(fixed_sdk) == 1 and isinstance(fixed_sdk[0], ClaimTypeSuccessionInput)
    fixed_yaml = lower_entry(
        prior_none.predicate,
        VocabularyField.model_validate(
            {
                "evidence_requirement": "captured",
                "evidence": ["waiver.ticket"],
                "resolution_policy": {"required_basis_kinds": None},
            }
        ),
        prior_none,
    )
    fixed_raw = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": prior_none.predicate,
                "evidence_requirement": "captured",
                "evidence": ["waiver.ticket"],
                "resolution_policy": {"required_basis_kinds": None},
            }
        ),
        tree=tree,
    )
    assert (
        claim_type_digest(fixed_sdk[0].successor)
        == claim_type_digest(fixed_yaml)
        == claim_type_digest(fixed_raw)
    )
    assert fixed_sdk[0].successor.resolution_policy.required_basis_kinds == ()


def test_h3_empty_nested_policies_partial_inverse_and_nested_clear_preserve_siblings() -> None:
    """H3: empty nested policies, evidence_admission_policy={}, partial inverse & nested CLEAR."""
    prior = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": "waiver.holder",
                "cardinality": "one",
                "allowed_subject_kinds": ["waiver"],
                "value": {"kind": "string"},
                "permitted_roles": ["normative", "observation"],
                "default_role": "normative",
                "evidence_requirement": "captured",
                "evidence": ["waiver.ticket"],
                "evidence_freshness": {"stale_after": "P7D"},
                "precedence": {
                    "roles": ["observation", "normative", "derivation"],
                    "revisable_by_procedures": ["observation"],
                },
                "admission_policy": {
                    "corroboration_requirements": [_CORROBORATION.model_dump(mode="json")],
                    "freeze_requirements": [_FREEZE.model_dump(mode="json")],
                },
                "inverse": {
                    "key": {"kind": "slot"},
                    "evidence_rules": ["evidence"],
                    "stale_after": "P5D",
                    "description": "Explicitly absent holder.",
                },
            }
        ),
        tree={},
    )
    tree = {claim_type_path(prior.predicate): render_claim_type(prior)}

    # 1. Empty ClaimPrecedence(), ClaimAdmissionPolicy(), evidence_admission_policy={}, inverse={}
    #    preserve every single predecessor value (zero diff!).
    class WaiverNoOpNested(Subject):
        kind: ClassVar[str] = "waiver"
        holder: Annotated[
            str | None,
            Field(
                policy=ClaimPolicy(
                    precedence=ClaimPrecedence(),
                    admission_policy=ClaimAdmissionPolicy(),
                    evidence_admission_policy={},
                    evidence_freshness={},
                    inverse={},
                )
            ),
        ] = None

    noop_members = subject_schema_inputs(
        [WaiverNoOpNested],
        existing_kinds={"waiver": True},
        existing_claim_types={prior.predicate: prior},
    )
    assert noop_members == []

    # YAML and raw evidence_admission_policy={} + inverse={} also preserve everything!
    yaml_noop = lower_entry(
        prior.predicate,
        VocabularyField.model_validate({"evidence_admission_policy": {}, "inverse": {}}),
        prior,
    )
    raw_noop = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": prior.predicate,
                "evidence_admission_policy": {},
                "inverse": {},
                "precedence": ClaimPrecedence(),
            }
        ),
        tree=tree,
    )
    assert yaml_noop.evidence_admission_policy == prior.evidence_admission_policy
    assert raw_noop.evidence_admission_policy == prior.evidence_admission_policy
    assert raw_noop.precedence == prior.precedence
    assert yaml_noop.inverse == prior.inverse
    assert raw_noop.inverse == prior.inverse

    # 2. Partial inverse edit preserves omitted description, key, and evidence_rules across all 3!
    class WaiverPartialInverse(Subject):
        kind: ClassVar[str] = "waiver"
        holder: Annotated[
            str | None,
            Field(policy=ClaimPolicy(inverse={"stale_after": "P3D"})),
        ] = None

    inv_sdk = subject_schema_inputs(
        [WaiverPartialInverse],
        existing_kinds={"waiver": True},
        existing_claim_types={prior.predicate: prior},
    )
    assert len(inv_sdk) == 1 and isinstance(inv_sdk[0], ClaimTypeSuccessionInput)
    inv_yaml = lower_entry(
        prior.predicate,
        VocabularyField.model_validate({"inverse": {"stale_after": "P3D"}}),
        prior,
    )
    inv_raw = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {"predicate": prior.predicate, "inverse": {"stale_after": "P3D"}}
        ),
        tree=tree,
    )
    assert (
        claim_type_digest(inv_sdk[0].successor)
        == claim_type_digest(inv_yaml)
        == claim_type_digest(inv_raw)
    )
    assert inv_sdk[0].successor.inverse is not None
    assert inv_sdk[0].successor.inverse.description == "Explicitly absent holder."
    assert inv_sdk[0].successor.inverse.evidence_rules == ("evidence",)
    assert inv_sdk[0].successor.inverse.stale_after is not None
    assert inv_sdk[0].successor.inverse.stale_after.microseconds == 3 * 86_400_000_000

    # 3. Nested CLEAR on inverse.description, inverse.stale_after, and freshness.stale_after.
    class WaiverNestedClear(Subject):
        kind: ClassVar[str] = "waiver"
        holder: Annotated[
            str | None,
            Field(
                policy=ClaimPolicy(
                    evidence_freshness={"stale_after": CLEAR},
                    inverse={"description": CLEAR, "stale_after": CLEAR},
                )
            ),
        ] = None

    cleared_sdk = subject_schema_inputs(
        [WaiverNestedClear],
        existing_kinds={"waiver": True},
        existing_claim_types={prior.predicate: prior},
    )
    assert len(cleared_sdk) == 1 and isinstance(cleared_sdk[0], ClaimTypeSuccessionInput)
    assert cleared_sdk[0].successor.evidence_freshness is None
    assert cleared_sdk[0].successor.inverse is not None
    assert cleared_sdk[0].successor.inverse.key == prior.inverse.key  # type: ignore[union-attr]
    assert cleared_sdk[0].successor.inverse.evidence_rules == ("evidence",)
    assert cleared_sdk[0].successor.inverse.description is None
    assert cleared_sdk[0].successor.inverse.stale_after is None
    # Non-clearable inverse.key / inverse.evidence_rules still refuse CLEAR.
    with pytest.raises(SchemaDefinitionError, match="cannot be cleared"):
        ClaimPolicy(inverse={"key": CLEAR})
    with pytest.raises(SchemaDefinitionError, match="cannot be cleared"):
        ClaimPolicy(inverse={"evidence_rules": CLEAR})


def test_h6_shared_predicate_compilation_is_order_independent_and_rejects_conflicts() -> None:
    """H6: shared predicates combine compatible explicit patches regardless of model order."""
    prior = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": "shared.status",
                "cardinality": "one",
                "allowed_subject_kinds": ["one", "two"],
                "value": {"kind": "enum", "members": ["a", "b"]},
                "evidence_freshness": {"stale_after": "P7D"},
                "resolution_policy": {"conflict_result": "refuse"},
            }
        ),
        tree={},
    )

    class One(Subject):
        status: Annotated[Literal["a", "b"] | None, Field(predicate="shared.status")] = None

    class Two(Subject):
        status: Annotated[
            Literal["a", "b"] | None,
            Field(
                predicate="shared.status",
                policy=ClaimPolicy(conflict_result="unresolved"),
            ),
        ] = None

    c_12 = compile_subject_schema(
        [One, Two],
        existing_kinds={"one": True, "two": True},
        existing_claim_types={"shared.status": prior},
    )
    c_21 = compile_subject_schema(
        [Two, One],
        existing_kinds={"one": True, "two": True},
        existing_claim_types={"shared.status": prior},
    )
    assert len(c_12.claim_types) == 1 and len(c_21.claim_types) == 1
    assert claim_type_digest(c_12.claim_types[0].claim_type) == claim_type_digest(
        c_21.claim_types[0].claim_type
    )
    assert c_12.claim_types[0].claim_type.resolution_policy.conflict_result == "unresolved"
    assert c_12.claim_types[0].claim_type.evidence_freshness == prior.evidence_freshness

    # Complementary explicit patches on different siblings combine cleanly in both orders.
    class OneFresh(Subject):
        kind: ClassVar[str] = "one"
        status: Annotated[
            Literal["a", "b"] | None,
            Field(
                predicate="shared.status",
                policy=ClaimPolicy(evidence_stale_after="P1D"),
            ),
        ] = None

    comp_12 = compile_subject_schema(
        [OneFresh, Two],
        existing_kinds={"one": True, "two": True},
        existing_claim_types={"shared.status": prior},
    )
    comp_21 = compile_subject_schema(
        [Two, OneFresh],
        existing_kinds={"one": True, "two": True},
        existing_claim_types={"shared.status": prior},
    )
    assert claim_type_digest(comp_12.claim_types[0].claim_type) == claim_type_digest(
        comp_21.claim_types[0].claim_type
    )
    assert comp_12.claim_types[0].claim_type.resolution_policy.conflict_result == "unresolved"
    assert comp_12.claim_types[0].claim_type.evidence_freshness is not None
    assert comp_12.claim_types[0].claim_type.evidence_freshness.stale_after.microseconds == (
        86_400_000_000
    )

    # Conflicting explicit patches refuse in BOTH orders.
    class OneRefuse(Subject):
        kind: ClassVar[str] = "one"
        status: Annotated[
            Literal["a", "b"] | None,
            Field(
                predicate="shared.status",
                policy=ClaimPolicy(conflict_result="refuse"),
            ),
        ] = None

    with pytest.raises(SchemaDefinitionError, match="conflicting"):
        compile_subject_schema([OneRefuse, Two], existing_claim_types={"shared.status": prior})
    with pytest.raises(SchemaDefinitionError, match="conflicting"):
        compile_subject_schema([Two, OneRefuse], existing_claim_types={"shared.status": prior})


def test_m1_custom_out_filename_companion_imports_and_collision_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M1: custom --out rewrites companion imports, works in packages, and avoids self-import."""
    ct = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": "waiver.status",
                "cardinality": "one",
                "allowed_subject_kinds": ["waiver"],
                "value": {"kind": "enum", "members": ["requested", "approved"]},
            }
        ),
        tree={},
    )
    stub = render_schema_stub(
        [ct.model_dump(mode="json")],
        subject_kinds=[OrientSubjectKind(kind="waiver", rule="keys", keys=("waiver.id",))],
    )

    # 1. Custom filename inside a real package: models.py + models_types.py
    pkg_dir = tmp_path / "custom_pkg"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    written_main, written_types = write_schema_stub_to(pkg_dir / "models.py", stub)
    assert written_main == pkg_dir / "models.py"
    assert written_types == pkg_dir / "models_types.py"
    assert written_types.is_file()
    main_src = written_main.read_text(encoding="utf-8")
    types_src = written_types.read_text(encoding="utf-8")
    assert "from .models_types import *" in main_src
    assert "from models_types import *" not in main_src
    assert "from .models import " in types_src
    assert "from schema import " not in types_src

    monkeypatch.syspath_prepend(str(tmp_path))
    import importlib

    mod = importlib.import_module("custom_pkg.models")
    assert hasattr(mod, "Waiver")
    assert hasattr(mod, "WaiverPatch")

    # 1b. Standalone directory (no __init__.py): models.py + models_types.py
    standalone_dir = tmp_path / "standalone_out"
    st_main, st_types = write_schema_stub_to(standalone_dir / "models.py", stub)
    assert st_main == standalone_dir / "models.py"
    assert st_types == standalone_dir / "models_types.py"
    assert st_types.is_file()
    st_main_src = st_main.read_text(encoding="utf-8")
    st_types_src = st_types.read_text(encoding="utf-8")
    assert "from models_types import *" in st_main_src
    assert "from .models_types import *" not in st_main_src
    assert "from models import " in st_types_src
    assert "from .models import " not in st_types_src

    # 1c. Default filename inside a package (pkg/schema.py) also uses package-relative imports.
    pkg2_dir = tmp_path / "default_pkg"
    pkg2_dir.mkdir()
    (pkg2_dir / "__init__.py").write_text("", encoding="utf-8")
    pkg2_main, pkg2_types = write_schema_stub_to(pkg2_dir / "schema.py", stub)
    assert pkg2_types == pkg2_dir / "schema_types.py"
    assert "from .schema_types import *" in pkg2_main.read_text(encoding="utf-8")
    assert "from .schema import " in pkg2_types.read_text(encoding="utf-8")

    # 1d. Both standalone and package outputs pass mypy cleanly!
    import subprocess
    import sys

    for target_files in (
        [str(st_main), str(st_types)],
        [str(written_main), str(written_types)],
        [str(pkg2_main), str(pkg2_types)],
    ):
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "mypy",
                "--no-error-summary",
                "--follow-imports=silent",
                *target_files,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, (
            f"mypy failed for {target_files}:\n{proc.stdout}\n{proc.stderr}"
        )

    # 2. Collision filename (--out schema_types.py) writes distinct companion (no self-import!).
    coll_main, coll_types = write_schema_stub_to(tmp_path / "coll" / "schema_types.py", stub)
    assert coll_main == tmp_path / "coll" / "schema_types.py"
    assert coll_types == tmp_path / "coll" / "schema_types_types.py"
    assert coll_types.is_file()
    coll_src = coll_main.read_text(encoding="utf-8")
    assert "from schema_types_types import *" in coll_src
    assert "from schema_types import *" not in coll_src

    # 3. Invalid Python identifier filename raises ValueError cleanly.
    with pytest.raises(ValueError, match="non-identifier"):
        write_schema_stub_to(tmp_path / "bad-name.py", stub)


def test_m2_stub_falls_back_to_evidence_admission_policy_for_none_with_shaped_rules() -> None:
    """M2: evidence_requirement='none' + shaped rule falls back to explicit admission policy."""
    ct = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": "waiver.tag",
                "cardinality": "one",
                "allowed_subject_kinds": ["waiver"],
                "value": {"kind": "string"},
                "evidence_requirement": "none",
                "evidence": ["waiver.ticket"],
            }
        ),
        tree={},
    )
    stub = render_schema_stub(
        [ct.model_dump(mode="json")],
        subject_kinds=[OrientSubjectKind(kind="waiver", rule="keys", keys=("waiver.id",))],
    )
    rendered_text = str(stub)
    assert "evidence_admission_policy=" in rendered_text
    assert 'evidence="none", contracts=' not in rendered_text
    assert 'evidence_requirement="none", contracts=' not in rendered_text

    ns: dict[str, object] = {}
    exec(compile(rendered_text, "schema.py", "exec"), ns)
    waiver_cls = ns["Waiver"]
    assert isinstance(waiver_cls, type) and issubclass(waiver_cls, Subject)
    diff = subject_schema_inputs(
        [waiver_cls],
        existing_kinds={"waiver": True},
        existing_claim_types={ct.predicate: ct},
    )
    assert diff == []


def test_l1_builtin_id_guard_catches_nested_runtime_annotations() -> None:
    """L1: nested runtime annotations wrapping Field(...) on built-in id refuse cleanly."""
    with pytest.raises(SchemaDefinitionError, match="built-in 'id'"):
        type(
            "BadListId",
            (Subject,),
            {"__annotations__": {"id": list[Annotated[str, Field(key=True)]], "title": str}},
        )

    with pytest.raises(SchemaDefinitionError, match="built-in 'id'"):
        type(
            "BadClassVarId",
            (Subject,),
            {"__annotations__": {"id": ClassVar[Annotated[str, Field()]], "title": str}},
        )


def test_r2_h3a_discriminated_union_inverse_key_replacement_and_parent_attribution() -> None:
    """R2 H3a: inverse.key discriminator switch replaces variant and propagates origins."""
    from cruxible_client.contracts.claim_type_inputs import (
        lower_claim_type_input_with_attribution,
    )
    from cruxible_client.contracts.claim_types import (
        ClaimInverseObjectKey,
        ClaimInverseObjectKeyPart,
    )

    seed_no_inv = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": "group.members",
                "cardinality": "many",
                "allowed_subject_kinds": ["group"],
                "value": {"kind": "subject", "subject_kinds": ["user"]},
                "evidence_requirement": "captured",
                "evidence": ["group.directory"],
            }
        ),
        tree={},
    )
    rule_id = seed_no_inv.evidence_admission_policy.rules[0].rule_id
    prior_object_key = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": "group.members",
                "cardinality": "many",
                "allowed_subject_kinds": ["group"],
                "value": {"kind": "subject", "subject_kinds": ["user"]},
                "evidence_requirement": "captured",
                "evidence": ["group.directory"],
                "inverse": {
                    "key": {"kind": "object_key", "predicate": "user.email"},
                    "evidence_rules": [rule_id],
                    "stale_after": "P7D",
                    "description": "User absent from directory",
                },
            }
        ),
        tree={},
    )
    tree_obj_key = {
        claim_type_path(prior_object_key.predicate): render_claim_type(prior_object_key)
    }

    # Direction 1: object_key -> object across raw, YAML, and SDK (stale "predicate" stripped!)
    raw_to_obj, attr_to_obj = lower_claim_type_input_with_attribution(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": "group.members",
                "inverse": {"key": {"kind": "object"}},
            }
        ),
        tree=tree_obj_key,
    )
    assert raw_to_obj.inverse is not None
    assert isinstance(raw_to_obj.inverse.key, ClaimInverseObjectKey)
    assert raw_to_obj.inverse.description == "User absent from directory"
    assert raw_to_obj.inverse.stale_after == prior_object_key.inverse.stale_after  # type: ignore[union-attr]
    assert raw_to_obj.inverse.evidence_rules == (rule_id,)
    assert attr_to_obj["inverse"] == "explicit"
    assert attr_to_obj["inverse.key"] == "explicit"
    assert attr_to_obj["inverse.key.kind"] == "explicit"
    assert attr_to_obj["inverse.description"] == "inherited"
    assert attr_to_obj["inverse.evidence_rules"] == "inherited"
    assert attr_to_obj["inverse.stale_after"] == "inherited"

    yaml_to_obj_entry = VocabularyField.model_validate({"inverse": {"key": {"kind": "object"}}})
    yaml_to_obj = lower_entry(prior_object_key.predicate, yaml_to_obj_entry, prior_object_key)
    assert claim_type_digest(yaml_to_obj) == claim_type_digest(raw_to_obj)

    class User(Subject):
        kind: ClassVar[str] = "user"
        email: Annotated[str, Field(key=True)]

    class GroupToObject(Subject):
        kind: ClassVar[str] = "group"
        members: Annotated[
            list[Ref[User]],
            Field(policy=ClaimPolicy(inverse={"key": {"kind": "object"}})),
        ]

    sdk_to_obj = compile_subject_schema(
        [GroupToObject],
        existing_kinds={"group": True, "user": True},
        existing_claim_types={"group.members": prior_object_key},
    )
    sdk_ct_obj = next(c for c in sdk_to_obj.claim_types if c.predicate == "group.members")
    assert claim_type_digest(sdk_ct_obj.claim_type) == claim_type_digest(raw_to_obj)
    assert sdk_ct_obj.attribution["inverse"] == "explicit"
    assert sdk_ct_obj.attribution["inverse.key"] == "explicit"
    assert sdk_ct_obj.attribution["inverse.description"] == "inherited"

    # Direction 2: object -> object_key + stale_after="P5D" propagates "explicit" upward!
    tree_obj = {claim_type_path(raw_to_obj.predicate): render_claim_type(raw_to_obj)}
    raw_to_part, attr_to_part = lower_claim_type_input_with_attribution(
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": "group.members",
                "inverse": {
                    "key": {"kind": "object_key", "predicate": "user.email"},
                    "stale_after": "P5D",
                },
            }
        ),
        tree=tree_obj,
    )
    assert raw_to_part.inverse is not None
    assert isinstance(raw_to_part.inverse.key, ClaimInverseObjectKeyPart)
    assert raw_to_part.inverse.key.predicate == "user.email"
    assert raw_to_part.inverse.stale_after is not None
    assert raw_to_part.inverse.stale_after.microseconds == 5 * 86_400_000_000
    assert raw_to_part.inverse.description == "User absent from directory"
    assert attr_to_part["inverse"] == "explicit"
    assert attr_to_part["inverse.key"] == "explicit"
    assert attr_to_part["inverse.key.kind"] == "explicit"
    assert attr_to_part["inverse.key.predicate"] == "explicit"
    assert attr_to_part["inverse.stale_after"] == "explicit"
    assert attr_to_part["inverse.evidence_rules"] == "inherited"
    assert attr_to_part["inverse.description"] == "inherited"

    yaml_to_part_entry = VocabularyField.model_validate(
        {
            "inverse": {
                "key": {"kind": "object_key", "predicate": "user.email"},
                "stale_after": "P5D",
            }
        }
    )
    yaml_to_part = lower_entry(raw_to_obj.predicate, yaml_to_part_entry, raw_to_obj)
    assert claim_type_digest(yaml_to_part) == claim_type_digest(raw_to_part)

    class GroupToPart(Subject):
        kind: ClassVar[str] = "group"
        members: Annotated[
            list[Ref[User]],
            Field(
                policy=ClaimPolicy(
                    inverse={
                        "key": {"kind": "object_key", "predicate": "user.email"},
                        "stale_after": "P5D",
                    }
                )
            ),
        ]

    sdk_to_part = compile_subject_schema(
        [GroupToPart],
        existing_kinds={"group": True, "user": True},
        existing_claim_types={"group.members": raw_to_obj},
    )
    sdk_ct_part = next(c for c in sdk_to_part.claim_types if c.predicate == "group.members")
    assert claim_type_digest(sdk_ct_part.claim_type) == claim_type_digest(raw_to_part)
    assert sdk_ct_part.attribution["inverse"] == "explicit"
    assert sdk_ct_part.attribution["inverse.key"] == "explicit"
    assert sdk_ct_part.attribution["inverse.stale_after"] == "explicit"
    assert sdk_ct_part.attribution["inverse.description"] == "inherited"


def test_r2_h3b_evidence_freshness_unknown_key_refused_and_inverse_json_schema_strict() -> None:
    """R2 H3b: unknown freshness keys refuse on all 3 paths; ClaimInverseInput schema strict."""
    from pydantic import ValidationError

    from cruxible_client.contracts.claim_type_inputs import ClaimInverseInput

    prior = _rich_predecessor()

    # 1. Unknown key alongside stale_after=None must refuse across raw, YAML, and SDK!
    with pytest.raises(ValidationError, match="stalee_after"):
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": "waiver.status",
                "evidence_freshness": {"stale_after": None, "stalee_after": "P3D"},
            }
        )
    with pytest.raises(ValidationError, match="evidence_freshness.tag"):
        ClaimTypeInputRecord.model_validate(
            {
                "predicate": "waiver.status",
                "evidence_freshness": {"tag": "wrong-tag"},
            }
        )
    with pytest.raises((ValidationError, ValueError), match="stalee_after"):
        bad_yaml_entry = VocabularyField.model_validate(
            {"evidence_freshness": {"stale_after": None, "stalee_after": "P3D"}}
        )
        lower_entry(prior.predicate, bad_yaml_entry, prior)

    class BadFreshSDK(Subject):
        kind: ClassVar[str] = "waiver"
        status: Annotated[
            Literal["requested", "approved", "revoked"],
            Field(
                policy=ClaimPolicy(evidence_freshness={"stale_after": None, "stalee_after": "P3D"})
            ),
        ]

    with pytest.raises((SchemaDefinitionError, ValidationError, ValueError), match="stalee_after"):
        compile_subject_schema(
            [BadFreshSDK],
            existing_kinds={"waiver": True},
            existing_claim_types={"waiver.status": prior},
        )

    # 2. ClaimInverseInput JSON schema keeps key/evidence_rules optional but rejects null/[].
    schema = ClaimInverseInput.model_json_schema()
    assert "key" not in schema.get("required", [])
    assert "evidence_rules" not in schema.get("required", [])
    key_schema = schema["properties"]["key"]
    assert "default" not in key_schema
    assert "anyOf" not in key_schema
    assert all(branch.get("type") != "null" for branch in key_schema.get("oneOf", []))
    rules_schema = schema["properties"]["evidence_rules"]
    assert "default" not in rules_schema
    assert rules_schema["type"] == "array"
    assert rules_schema["minItems"] == 1
    assert "anyOf" not in rules_schema
    # Runtime still allows empty partial inverse while rejecting explicit null / [].
    empty_inv = ClaimInverseInput.model_validate({})
    assert empty_inv.model_fields_set == set()
    with pytest.raises(ValidationError):
        ClaimInverseInput.model_validate({"key": None})
    with pytest.raises(ValidationError):
        ClaimInverseInput.model_validate({"evidence_rules": None})
    with pytest.raises(ValidationError):
        ClaimInverseInput.model_validate({"evidence_rules": []})
