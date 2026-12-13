"""The value type, key parts and authority of a mapping are fixed at acceptance."""

from __future__ import annotations

from typing import Any

import pytest

from cruxible_client.contracts.procedures.authored import lower_procedure_spec
from cruxible_core.procedures.claims_typing import ClaimsTypingRefused, validate_claims_templates
from tests.core_support._light_capture_support import record_contract
from tests.core_support._subject_kind_support import keyed_subject_kind
from tests.support.procedures import procedure_definition
from tests.test_procedures.test_claims_terminal import (
    KIND,
    PREDICATE,
    ROW,
    claim_type,
    claims_spec,
    entries_layout,
)


def check(spec: Any, ct: Any = None) -> None:
    definition = procedure_definition(**lower_procedure_spec(spec).definition)
    definitions = {
        f"SubjectKind:{KIND}": keyed_subject_kind(KIND, (KIND + ".cve_id",)),
        f"ClaimType:{KIND}.cve_id": claim_type(KIND + ".cve_id", "string"),
        f"ClaimType:{PREDICATE}": ct or claim_type(),
        ROW.identity.qualified: ROW,
        # The extract's row and field types come from the kind's layout.
        "CaptureContract:test.orders-v1": entries_layout(record_contract()),
    }
    validate_claims_templates(definition, lambda identity: definitions.get(identity.qualified))


def test_claims_accepts_a_typed_extracted_field() -> None:
    check(claims_spec())


def test_claims_refuses_a_value_edge_that_is_not_assignable() -> None:
    with pytest.raises(ClaimsTypingRefused, match="not assignable"):
        check(claims_spec(), claim_type(value="bool"))


def test_claims_refuses_a_literal_outside_the_value_type() -> None:
    with pytest.raises(ClaimsTypingRefused, match="literal does not fit"):
        check(claims_spec(mappings=[{"type": PREDICATE, "value": "Maybe"}]))


def test_claims_refuses_a_role_or_replaces_override_outside_the_policy() -> None:
    with pytest.raises(ValueError, match="claims_replaces_forbidden"):
        check(
            claims_spec(mappings=[{"type": PREDICATE, "value": "open", "replaces": ["normative"]}])
        )
    with pytest.raises(ClaimsTypingRefused, match="claims_role_forbidden"):
        check(
            claims_spec(mappings=[{"type": PREDICATE, "value": "open", "role": "normative"}]),
            claim_type(permitted_roles=["observation"]),
        )


def test_claims_refuses_missing_or_extra_subject_key_parts() -> None:
    data = claims_spec().model_dump(mode="python", by_alias=True)
    data["steps"][-1]["subject"]["key"] = {"wrong": "CVE-2026-0001"}
    from tests.support.procedures import procedure_spec

    with pytest.raises(ClaimsTypingRefused, match="key part"):
        check(procedure_spec(base=data))


def test_claims_hints_item_fields_when_extracted_field_omits_fields_prefix() -> None:
    with pytest.raises(ClaimsTypingRefused, match=r"\$item\.fields\.status"):
        check(claims_spec(mappings=[{"type": PREDICATE, "value": "$item.status"}]))


def test_historical_procedure_claim_template_parses_retired_role_while_new_authoring_refuses(
    tmp_path: Any,
) -> None:
    """Historical Procedures with role/replaces=='environment_binding' stay parseable and
    byte-identical, while newly authored ClaimTemplateSpec and live proposals refuse."""

    from pydantic import ValidationError

    from cruxible_client.contracts.captures import capture_contract_path, render_capture_contract
    from cruxible_client.contracts.claim_types import claim_type_path, render_claim_type
    from cruxible_client.contracts.policies import (
        ClaimEvidenceAdmissionPolicy,
        ClaimEvidenceAdmissionRule,
    )
    from cruxible_client.contracts.procedures.artifacts import (
        parse_procedure,
        procedure_path,
        render_procedure,
    )
    from cruxible_client.contracts.procedures.authored import ClaimTemplateSpec
    from cruxible_client.contracts.shapes import contract_path, render_contract
    from cruxible_client.contracts.subject_kinds import render_subject_kind, subject_kind_path
    from cruxible_core.proposals.proposals import ProposalAdmissionRequest
    from tests.core_support._identity_support import accept_tree
    from tests.core_support._support import initialize_local
    from tests.core_support._write_support import OWNER
    from tests.support.procedures import procedure_artifact

    with pytest.raises(ValidationError):
        ClaimTemplateSpec.model_validate(
            {"type": PREDICATE, "value": "open", "role": "environment_binding"}
        )
    with pytest.raises(ValidationError):
        ClaimTemplateSpec.model_validate(
            {"type": PREDICATE, "value": "open", "replaces": ["environment_binding"]}
        )

    lowered = lower_procedure_spec(claims_spec()).definition
    nodes = list(lowered["nodes"])
    claims_node = dict(nodes[-1])
    template = dict(claims_node["claims"][0])
    template["role"] = "environment_binding"
    template["replaces"] = ["environment_binding"]
    claims_node["claims"] = [template]
    nodes[-1] = claims_node
    definition = procedure_definition(
        **{**lowered, "name": "test.historical_env_binding_claims", "nodes": nodes}
    )
    historical = procedure_artifact(definition)
    path = procedure_path(historical.identity.name)
    frozen_bytes = render_procedure(historical)
    parsed = parse_procedure(frozen_bytes, path=path)
    assert render_procedure(parsed) == frozen_bytes

    # Raw live proposal admission refuses retired environment_binding on Procedure Claim templates.
    instance, _owner = initialize_local(tmp_path)
    historical_ct = claim_type(
        permitted_roles=["derivation", "environment_binding", "normative", "observation"],
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
            rules=(
                ClaimEvidenceAdmissionRule(
                    rule_id="fixture",
                    claim_roles=("derivation", "environment_binding", "normative", "observation"),
                    capture_contracts=("test.orders-v1",),
                    admission="direct",
                    subject_binding="exact_claim_subject",
                ),
            )
        ),
    )
    capture_contract = entries_layout(record_contract())
    setup_tree: dict[str, bytes] = {
        subject_kind_path(KIND): render_subject_kind(keyed_subject_kind(KIND, (KIND + ".cve_id",))),
        claim_type_path(KIND + ".cve_id"): render_claim_type(
            claim_type(KIND + ".cve_id", "string")
        ),
        claim_type_path(PREDICATE): render_claim_type(historical_ct),
        contract_path(ROW.name, ROW.version): render_contract(ROW),
        capture_contract_path(capture_contract.identity.name): render_capture_contract(
            capture_contract
        ),
    }
    accept_tree(instance, setup_tree, name="seed-historical-ct")

    head = instance.accepted_coordinate()
    candidate_tree = instance.tree_at(head.git_oid)
    candidate_tree[path] = frozen_bytes
    proposed = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/retired-role-procedure",
            proposed_base_oid=head.git_oid,
        ),
        candidate_tree=candidate_tree,
        timestamp="2026-12-12T12:00:00.000000Z",
    )
    assert proposed.evaluation.verdict == "refused"
    assert any("environment_binding" in diag.message for diag in proposed.evaluation.diagnostics)
