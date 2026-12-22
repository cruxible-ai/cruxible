"""Authored query coverage against all 50 frozen security-kit definitions."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from cruxible_client.contracts.authoring.inputs import QueryDefinitionInput, lower_authoring_input
from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.claim_types import ClaimType, claim_type_path, render_claim_type
from cruxible_client.contracts.query.authored import (
    QuerySpecError,
    QuerySpecInput,
    lower_query_spec,
    parse_filter,
    query_spec_from_definition,
)
from cruxible_client.contracts.query.definitions import (
    parse_query_definition,
    query_definition_digest,
    render_query_definition,
)
from cruxible_core.authoring.lowering import _render_non_procedure_member
from cruxible_core.service.discovery.authored_query import (
    AuthoredQueryResolver,
    candidate_query_vocabulary,
)
from cruxible_core.service.read_refusals import ReadRefusalError
from tests.support.claim_types import claim_type_changes

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures/security_authored_queries.json").read_text()
)


@pytest.fixture(scope="module")
def tree():
    return {
        claim_type_path(q["predicate"]): render_claim_type(ClaimType.model_validate(q))
        for q in FIXTURE["claim_types"]
    }


@pytest.fixture(scope="module")
def resolver(tree):
    return AuthoredQueryResolver(candidate_query_vocabulary(tree))


@pytest.mark.parametrize("case", FIXTURE["queries"], ids=lambda case: case["authored"]["query"])
def test_all_kit_queries_lower_to_exact_typed_tree(case, resolver, tree):
    spec = QuerySpecInput.model_validate(case["authored"])
    query = lower_query_spec(spec, resolver)
    body = query.model_dump(mode="json")
    body.pop("pins", None)
    assert hashlib.sha256(canonical_bytes(body)).hexdigest() == case["tree_sha256"]
    payload = lower_authoring_input(
        QueryDefinitionInput(kind="query_definition", query_definition=spec)
    )
    path, wire, digest = _render_non_procedure_member(payload, tree=tree)
    stored = parse_query_definition(wire, path=path)
    assert stored.artifact_format == "cruxible-query-definition-v3"
    assert query_definition_digest(stored).tagged == digest
    assert b'"tag"' not in wire
    assert b'"result_binding"' not in wire
    assert b'"result_cardinality"' not in wire
    assert render_query_definition(stored) == wire
    assert lower_query_spec(query_spec_from_definition(stored), resolver) == query


def simple(**changes):
    return QuerySpecInput.model_validate(
        {
            "query": "test.authored",
            "from": {"incident": "security.incident"},
            "fields": ["incident", "incident.name"],
            **changes,
        }
    )


@pytest.mark.parametrize(
    "expression",
    [
        'incident.name == "x" or incident.name == "y" and not exists incident.status',
        '(incident.name == "x" or incident.name == "y") and exists incident.status',
        'not (incident.name in ("x", "y"))',
        "incident.name == $name",
    ],
)
def test_filters_have_stable_roundtrip(expression, resolver):
    query = lower_query_spec(simple(where=expression, params={"name": "string"}), resolver)
    assert lower_query_spec(query_spec_from_definition(query), resolver) == query


@pytest.mark.parametrize(
    "expression,column",
    [
        ("incident.name >> 0", 16),
        ("incident.name ==", 17),
        ('(incident.name == "x"', 22),
        ("incident.name in ()", 19),
    ],
)
def test_syntax_refusals_have_authored_path_and_column(expression, column):
    with pytest.raises(QuerySpecError) as caught:
        parse_filter(expression, path="$.hops[1]")
    assert caught.value.error_code == "cruxible.query.filter_invalid"
    assert caught.value.field_path == "$.hops[1]"
    assert caught.value.column == column
    assert "column" in str(caught.value)


@pytest.mark.parametrize(
    "changes,code,path",
    [
        ({"fields": ["incident.nmae"]}, "unknown_field", "$.fields[0]"),
        ({"where": "incident.name == $missing"}, "parameter_undeclared", "$.where"),
        ({"where": "incident.name == 3"}, "value_type_mismatch", "$.where"),
        ({"where": 'incident.status == "not-a-status"'}, "unknown_member", "$.where"),
        ({"where": 'incident.status > "active"'}, "operator_not_applicable", "$.where"),
        ({"hops": [{"other": "incident.name"}]}, "follow_not_relation", "$.hops[0]"),
        (
            {"hops": [{"other": "<incident.security.incident.vulnerability"}]},
            "follow_not_incoming",
            "$.hops[0]",
        ),
    ],
)
def test_refusal_table(changes, code, path, resolver):
    with pytest.raises((QuerySpecError, ReadRefusalError)) as caught:
        lower_query_spec(simple(**changes), resolver)
    assert caught.value.error_code == "cruxible.query." + code
    assert caught.value.field_path == path


def test_model_is_closed():
    with pytest.raises(ValidationError):
        simple(unknown=True)
    with pytest.raises(ValidationError):
        simple(hops=[{"a": "incident.name", "b": "incident.name"}])


def test_lowering_preserves_the_current_query_spec_digest(tree, resolver):
    query = lower_query_spec(simple(), resolver)
    payload = lower_authoring_input(
        QueryDefinitionInput(kind="query_definition", query_definition=query)
    )
    path, wire, digest = _render_non_procedure_member(payload, tree=tree)
    new = parse_query_definition(wire, path=path)
    assert new.artifact_format == "cruxible-query-definition-v3"
    assert render_query_definition(new) == wire
    assert query_definition_digest(new).tagged == digest
    assert query_definition_digest(query).tagged == digest


def test_reverse_shorthand_and_multiple_target_kinds(resolver):
    explicit = simple(
        hops=[
            {"vulnerability": "incident.vulnerability!"},
            {"assessment": "<vulnerability.security.assessment.vulnerability!"},
        ]
    )
    shorthand = simple(
        hops=[
            {"vulnerability": "incident.vulnerability!"},
            {"assessment": "<assessment.vulnerability!"},
        ]
    )
    assert lower_query_spec(explicit, resolver) == lower_query_spec(shorthand, resolver)


def test_authored_errors_are_mapped_through_authoring_refusals(tree):
    from cruxible_core.authoring.lowering import AuthoringLoweringError

    payload = lower_authoring_input(
        QueryDefinitionInput(
            kind="query_definition", query_definition=simple(where="incident.name >> 0")
        )
    )
    with pytest.raises(AuthoringLoweringError) as caught:
        _render_non_procedure_member(payload, tree=tree)
    assert caught.value.code == "cruxible.query.filter_invalid"
    assert caught.value.offending_element == "$.where"
    assert "$.where" in str(caught.value)
    assert "column 16" in str(caught.value)


@pytest.mark.parametrize("size", [10, 1000])
def test_indexed_vocabulary_only_reads_definition_paths(tree, size):
    class CountedTree(dict):
        def __iter__(self):
            raise AssertionError("indexed authoring must not enumerate the accepted tree")

        def get(self, key, default=None):
            assert not key.startswith("claims/")
            return super().get(key, default)

    population = CountedTree(tree)
    population.update({f"claims/{i}.json": b"unread" for i in range(size)})
    paths = tuple(tree)
    assert candidate_query_vocabulary(population, paths=paths) == candidate_query_vocabulary(tree)


def test_decimal_filter_preserves_its_exact_spelling(resolver):
    from dataclasses import replace

    from cruxible_core.service.discovery.query_vocabulary import QueryVocabulary

    info = resolver.vocabulary.predicates["security.incident.name"]
    numeric = replace(
        info,
        value_type="decimal",
        claim_type=info.claim_type.model_copy(
            update=claim_type_changes(value_type={"type": "number"}, canonical_form=())
        ),
    )
    vocabulary = QueryVocabulary(
        predicates={numeric.predicate: numeric}, kinds=("security.incident",)
    )
    query = lower_query_spec(
        simple(where="incident.name > 0.100"), AuthoredQueryResolver(vocabulary)
    )
    assert query.where.value_type == "decimal"
    assert query.where.right.value == "0.100"
    assert parse_filter("incident.name > 0.100").operands[1].kind == "decimal"


def test_v3_preserves_opaque_literal_tags_and_kinds(tree, resolver):
    from cruxible_client.contracts.query.grammar import (
        QueryLiteralRef,
        QueryProjection,
        QueryProjectionField,
    )

    query = lower_query_spec(simple(), resolver).model_copy(
        update={
            "artifact_format": "cruxible-query-definition-v3",
            "projection": QueryProjection(
                fields=(
                    QueryProjectionField(
                        name="data",
                        value=QueryLiteralRef(
                            value={"tag": "user", "nested": [{"tag": "also-user", "kind": "data"}]}
                        ),
                    ),
                )
            ),
        }
    )
    wire = render_query_definition(query)
    restored = type(query).model_validate_json(wire)
    assert restored.projection == query.projection
    assert restored.projection.fields[0].value.value["tag"] == "user"
    assert restored.projection.fields[0].value.value["nested"][0]["tag"] == "also-user"


def test_compact_v3_input_restores_equal_budgets_before_spec_defaults(resolver):
    from cruxible_client.contracts.authoring.models import QueryDefinitionAuthoringPayload

    query = lower_query_spec(simple(limit=2000), resolver).model_copy(
        update={"artifact_format": "cruxible-query-definition-v3"}
    )
    wire = json.loads(render_query_definition(query))
    assert "default_budgets" not in wire
    payload = QueryDefinitionAuthoringPayload.model_validate({"query_definition": wire})
    assert payload.query_definition.default_budgets == query.maximum_budgets
    assert payload.query_definition.maximum_budgets == query.maximum_budgets


def test_v3_artifact_entry_restores_its_default_binding(tree):
    from cruxible_client.authoring.examples import query_ontology_example

    payload = lower_authoring_input(query_ontology_example())
    path, wire, digest = _render_non_procedure_member(payload, tree=tree)
    body = json.loads(wire)
    assert "binding" not in body["entry"]
    assert "result_binding" not in body
    query = parse_query_definition(wire, path=path)
    assert query.result_binding == query.entry.binding == "definition"
    assert query_definition_digest(query).tagged == digest


def test_kit_snapshot_and_carried_successor_use_the_query_codec(tree):
    from cruxible_core.claims.claim_type_migrations import _canonical_successor_bytes
    from cruxible_core.claims.closure import parse_dependency_artifact
    from cruxible_core.service.kits import _render

    payload = lower_authoring_input(
        QueryDefinitionInput(kind="query_definition", query_definition=simple())
    )
    path, wire, _ = _render_non_procedure_member(payload, tree=tree)
    body = json.loads(wire)
    body["lifecycle"] = {"state": "live", "predecessor_digest": None}
    snapshot, digest = _render(path, body)
    assert snapshot == wire
    current = parse_dependency_artifact(path, snapshot)
    assert current.artifact_digest == digest
    successor = _canonical_successor_bytes(
        current=current,
        content=snapshot,
        disposition="successor",
        replacements={},
        supplied=None,
        successor_type=None,
    )
    parsed = parse_query_definition(successor, path=path)
    assert parsed.lifecycle.predecessor_digest == digest
    assert parsed.artifact_format == "cruxible-query-definition-v3"


def test_declared_empty_kind_is_an_authored_entry():
    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.subject_kinds import (
        SubjectKind,
        SubjectKindMinted,
        render_subject_kind,
        subject_kind_path,
    )

    kind = SubjectKind(
        identity=ArtifactIdentity(kind="SubjectKind", name="test.empty"),
        identity_rule=SubjectKindMinted(),
    )
    path = subject_kind_path(kind.identity.name)
    vocabulary = candidate_query_vocabulary({path: render_subject_kind(kind)}, paths=(path,))
    spec = QuerySpecInput.model_validate(
        {"query": "test.empty_query", "from": {"item": "test.empty"}, "fields": ["item"]}
    )
    assert lower_query_spec(spec, AuthoredQueryResolver(vocabulary)).entry.subject_kinds == (
        "test.empty",
    )


def test_role_projection_derives_its_default_name(resolver):
    query = lower_query_spec(simple(fields=["role(incident.status)"]), resolver)
    assert query.projection.fields[0].name == "status"
    assert query.projection.fields[0].value.field == "role"


def test_non_scalar_fields_project_and_include_but_do_not_order(resolver):
    from dataclasses import replace

    from cruxible_core.service.discovery.query_vocabulary import QueryVocabulary

    info = resolver.vocabulary.predicates["security.incident.name"]
    opaque = replace(info, value_type="json")
    vocabulary = QueryVocabulary(
        predicates={opaque.predicate: opaque}, kinds=("security.incident",)
    )
    local = AuthoredQueryResolver(vocabulary)
    query = lower_query_spec(simple(include={"body": "incident.name"}), local)
    assert query.projection.fields[1].value.predicate == opaque.predicate
    assert query.includes[0].predicate == opaque.predicate
    assert (
        lower_query_spec(simple(where="exists incident.name"), local).where.kind == "claim_presence"
    )
    with pytest.raises(ReadRefusalError) as caught:
        lower_query_spec(simple(order=["incident.name"]), local)
    assert caught.value.error_code == "cruxible.query.operator_not_applicable"


def test_authored_structural_refusal_stays_typed_and_scopes_to_its_member(tree):
    from cruxible_core.authoring.lowering import AuthoringLoweringError, _rescope_member_error

    spec = simple(limit=2001)
    payload = lower_authoring_input(
        QueryDefinitionInput(kind="query_definition", query_definition=spec)
    )
    with pytest.raises(AuthoringLoweringError) as caught:
        _render_non_procedure_member(payload, tree=tree)
    assert caught.value.code == "cruxible.authoring.query_definition_invalid"
    error = AuthoringLoweringError(
        code="cruxible.query.unknown_field",
        offending_element="$.hops[1]",
        message="unknown",
        repairs=(),
    )
    scoped = _rescope_member_error(error, index=3, sibling_member_by_claim_id={})
    assert scoped.offending_element == "members[3].hops[1]"


@pytest.mark.parametrize(
    "changes,path",
    [
        ({"where": ""}, "$.where"),
        ({"hops": [{"vulnerability": "incident.vulnerability where "}]}, "$.hops[0]"),
    ],
)
def test_empty_authored_filters_refuse_instead_of_widening(changes, path, resolver):
    with pytest.raises(QuerySpecError) as caught:
        lower_query_spec(simple(**changes), resolver)
    assert caught.value.error_code == "cruxible.query.filter_invalid"
    assert caught.value.field_path == path


@pytest.mark.parametrize("expression", ['"x" == "y"', '$param == "x"', "true == false"])
def test_filter_left_operand_must_be_a_value_reference(expression):
    with pytest.raises(QuerySpecError) as caught:
        parse_filter(expression)
    assert caught.value.error_code == "cruxible.query.filter_invalid"
    assert caught.value.column == 1


def test_entry_and_hop_grammar_accept_token_whitespace(resolver):
    spec = simple(
        **{"from": {"incident": "security.incident=$incident"}},
        params={"incident": "string"},
        hops=[
            {
                "vulnerability": (
                    "incident.vulnerability!:security.vulnerability "
                    "  where   exists vulnerability.cve_id"
                )
            }
        ],
    )
    query = lower_query_spec(spec, resolver)
    assert query.entry.subject_id.parameter == "incident"
    assert query.traversal[0].required
    assert query.traversal[0].where.kind == "claim_presence"


def test_authored_query_repetition_is_a_noop_and_revisions_bind_the_predecessor(tree):
    from cruxible_client.contracts.artifacts import ArtifactLifecycle
    from cruxible_core.authoring.lowering import AuthoringLoweringError

    payload = lower_authoring_input(
        QueryDefinitionInput(kind="query_definition", query_definition=simple())
    )
    path, wire, digest = _render_non_procedure_member(payload, tree=tree)
    accepted = {**tree, path: wire}
    assert _render_non_procedure_member(payload, tree=accepted) == (
        path,
        wire,
        digest,
    )
    revised = lower_authoring_input(
        QueryDefinitionInput(
            kind="query_definition", query_definition=simple(description="Revised query.")
        )
    )
    _, updated, updated_digest = _render_non_procedure_member(revised, tree=accepted)
    assert updated_digest != digest
    assert parse_query_definition(updated, path=path).lifecycle.predecessor_digest == digest
    retired = parse_query_definition(updated, path=path).model_copy(
        update={"lifecycle": ArtifactLifecycle(state="retired", predecessor_digest=updated_digest)}
    )
    with pytest.raises(AuthoringLoweringError) as caught:
        _render_non_procedure_member(payload, tree={**tree, path: render_query_definition(retired)})
    assert caught.value.code == "cruxible.query_definition.lifecycle_invalid"


@pytest.mark.parametrize("expression", ["incident == 3", "now > 1"])
def test_non_predicate_reference_literals_are_type_checked(expression, resolver):
    with pytest.raises(QuerySpecError) as caught:
        lower_query_spec(simple(where=expression), resolver)
    assert caught.value.error_code == "cruxible.query.value_type_mismatch"


def test_get_does_not_render_an_unlowerable_or_different_filter_tree(resolver):
    from cruxible_client.contracts.query.grammar import (
        QueryClaimFieldRef,
        QueryComparisonFilter,
        QueryLiteralRef,
        QueryNegationFilter,
    )

    query = lower_query_spec(simple(where='incident.name in ("one", "two")'), resolver)
    explicit = query.model_copy(update={"where": QueryNegationFilter(operand=query.where)})
    with pytest.raises(ValueError, match="typed definition"):
        query_spec_from_definition(explicit)
    role_filter = QueryComparisonFilter(
        left=QueryClaimFieldRef(
            binding="incident", predicate="security.incident.status", field="role"
        ),
        operator="eq",
        right=QueryLiteralRef(value="observation"),
        value_type="string",
    )
    with pytest.raises(ValueError, match="typed definition"):
        query_spec_from_definition(query.model_copy(update={"where": role_filter}))


def test_ambiguous_field_and_reverse_typo_keep_compact_refusals(resolver):
    from dataclasses import replace

    from cruxible_core.service.discovery.query_vocabulary import QueryVocabulary

    info = resolver.vocabulary.predicates["security.incident.name"]
    left = replace(info, predicate="test.left.name", subject_kinds=("test.left",))
    right = replace(info, predicate="test.right.name", subject_kinds=("test.right",))
    ambiguous = AuthoredQueryResolver(
        QueryVocabulary(
            predicates={left.predicate: left, right.predicate: right},
            kinds=("test.left", "test.right"),
        )
    )
    with pytest.raises(ReadRefusalError) as caught:
        ambiguous.field(("test.left", "test.right"), "name", path="$.fields[0]")
    assert caught.value.error_code == "cruxible.query.ambiguous_field"
    assert set(caught.value.candidates) == {left.predicate, right.predicate}
    spec = simple(
        hops=[
            {"vulnerability": "incident.vulnerability!"},
            {"assessment": "<assessment.vulnerabilty!"},
        ]
    )
    with pytest.raises(ReadRefusalError) as caught:
        lower_query_spec(spec, resolver)
    assert caught.value.error_code == "cruxible.query.unknown_field"
    assert caught.value.field_path == "$.hops[1]"
    assert "security.assessment.vulnerability" in caught.value.candidates


@pytest.mark.parametrize(
    "params,code", [({}, "parameter_undeclared"), ({"id": "integer"}, "value_type_mismatch")]
)
def test_entry_parameter_refusals_distinguish_missing_from_wrong_type(params, code, resolver):
    spec = simple(**{"from": {"incident": "security.incident=$id"}}, params=params)
    with pytest.raises(QuerySpecError) as caught:
        lower_query_spec(spec, resolver)
    assert caught.value.error_code == "cruxible.query." + code
    assert caught.value.field_path == "$.from"


@pytest.mark.parametrize("family", ["claim_type", "subject_kind"])
@pytest.mark.parametrize("size", [10, 2100])
def test_immutable_vocabulary_metadata_is_parsed_once_at_two_sizes(family, size, resolver):
    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.subject_kinds import (
        SubjectKind,
        SubjectKindMinted,
        render_subject_kind,
        subject_kind_path,
    )
    from cruxible_core.service.discovery import authored_query

    metadata = {}
    template = resolver.vocabulary.predicates["security.incident.name"].claim_type
    for index in range(size):
        name = f"test.cache_{family}_{size}.item_{index}"
        if family == "claim_type":
            definition = template.model_copy(
                update={
                    "identity": ArtifactIdentity(kind="ClaimType", name=name),
                    "predicate": name,
                }
            )
            metadata[claim_type_path(name)] = render_claim_type(definition)
        else:
            kind = SubjectKind(
                identity=ArtifactIdentity(kind="SubjectKind", name=name),
                identity_rule=SubjectKindMinted(),
            )
            metadata[subject_kind_path(name)] = render_subject_kind(kind)
    cache = (
        authored_query._predicate_info if family == "claim_type" else authored_query._declared_kind
    )
    before = cache.cache_info()
    paths = tuple(metadata)
    first = candidate_query_vocabulary(metadata, paths=paths)
    after_first = cache.cache_info()
    assert after_first.misses - before.misses == size
    second = candidate_query_vocabulary(metadata, paths=paths)
    after_second = cache.cache_info()
    assert second == first
    assert after_second.misses == after_first.misses
    assert after_second.hits - after_first.hits == size


def test_get_keeps_unconstrained_hop_targets_in_the_typed_definition(resolver):
    query = lower_query_spec(simple(hops=[{"vulnerability": "incident.vulnerability!"}]), resolver)
    step = query.traversal[0].model_copy(update={"target_subject_kinds": ()})
    query = query.model_copy(update={"traversal": (step,)})
    with pytest.raises(ValueError, match="explicit typed definition"):
        query_spec_from_definition(query)


@pytest.mark.parametrize("kind", ["literal", "parameter"])
def test_get_keeps_non_reference_order_keys_in_the_typed_definition(kind, resolver):
    from cruxible_client.contracts.query.grammar import (
        QueryLiteralRef,
        QueryOrdering,
        QueryParameterRef,
    )

    query = lower_query_spec(simple(params={"name": "string"}), resolver)
    key = (
        QueryLiteralRef(value="fixed") if kind == "literal" else QueryParameterRef(parameter="name")
    )
    query = query.model_copy(update={"orderings": (QueryOrdering(key=key, value_type="string"),)})
    with pytest.raises(ValueError, match="explicit typed definition"):
        query_spec_from_definition(query)


@pytest.mark.parametrize(
    "binding", ["now", "and", "or", "not", "exists", "in", "true", "false", "null"]
)
@pytest.mark.parametrize("location", ["from", "hop"])
def test_reserved_binding_names_refuse_with_a_rename_repair(binding, location, resolver):
    spec = (
        simple(**{"from": {binding: "security.incident"}}, fields=[binding])
        if location == "from"
        else simple(hops=[{binding: "incident.vulnerability!"}])
    )
    with pytest.raises(QuerySpecError, match="rename the binding") as caught:
        lower_query_spec(spec, resolver)
    assert caught.value.error_code == "cruxible.query.unknown_field"
    assert caught.value.field_path == ("$.from" if location == "from" else "$.hops[0]")


@pytest.mark.parametrize("wrapper", ["parentheses", "not"])
def test_deep_filters_refuse_with_a_source_column_instead_of_recursing(wrapper, resolver):
    atom = 'incident.name == "x"'
    expression = "(" * 400 + atom + ")" * 400 if wrapper == "parentheses" else "not " * 400 + atom
    with pytest.raises(QuerySpecError, match="at most 64") as caught:
        lower_query_spec(simple(where=expression), resolver)
    assert caught.value.error_code == "cruxible.query.filter_invalid"
    assert caught.value.field_path == "$.where"
    assert caught.value.column == (65 if wrapper == "parentheses" else 257)
    within_limit = "(" * 64 + atom + ")" * 64 if wrapper == "parentheses" else "not " * 64 + atom
    assert parse_filter(within_limit)


@pytest.mark.parametrize("family", ["claim_type", "subject_kind"])
def test_candidate_vocabulary_metadata_caches_evict_at_a_finite_capacity(family, resolver):
    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.subject_kinds import (
        SubjectKind,
        SubjectKindMinted,
        render_subject_kind,
        subject_kind_path,
    )
    from cruxible_core.service.discovery import authored_query

    cache = (
        authored_query._predicate_info if family == "claim_type" else authored_query._declared_kind
    )
    cache.cache_clear()
    capacity = cache.cache_info().maxsize
    assert capacity is not None and capacity <= 4096
    template = resolver.vocabulary.predicates["security.incident.name"].claim_type
    first = None
    try:
        for index in range(capacity + 1):
            name = f"test.bounded_{family}.item_{index}"
            if family == "claim_type":
                definition = template.model_copy(
                    update={
                        "identity": ArtifactIdentity(kind="ClaimType", name=name),
                        "predicate": name,
                    }
                )
                args = (claim_type_path(name), render_claim_type(definition))
            else:
                definition = SubjectKind(
                    identity=ArtifactIdentity(kind="SubjectKind", name=name),
                    identity_rule=SubjectKindMinted(),
                )
                args = (subject_kind_path(name), render_subject_kind(definition))
            if first is None:
                first = args
            cache(*args)
        assert cache.cache_info().currsize == capacity
        assert cache.cache_info().misses == capacity + 1
        assert first is not None
        cache(*first)
        assert cache.cache_info().misses == capacity + 2
        assert cache.cache_info().currsize == capacity
    finally:
        cache.cache_clear()


@pytest.mark.parametrize("separator", [" where ", "   where   ", "\twhere\t"])
def test_hop_filter_refusals_count_columns_in_the_entire_hop(separator, resolver):
    expression = (
        "incident.vulnerability!: security.vulnerability" + separator + "vulnerability.cve_id >> 0"
    )
    with pytest.raises(QuerySpecError) as caught:
        lower_query_spec(simple(hops=[{"vulnerability": expression}]), resolver)
    assert caught.value.error_code == "cruxible.query.filter_invalid"
    assert caught.value.field_path == "$.hops[0]"
    assert caught.value.column == expression.index(">>") + 2
    assert f"column {expression.index('>>') + 2}:" in str(caught.value)


def test_authored_query_lowers_directly_to_a_pinless_v3_definition(resolver):
    from cruxible_client.contracts.query.definitions import QueryDefinition

    query = lower_query_spec(simple(), resolver)
    assert isinstance(query, QueryDefinition)
    assert query.artifact_format == "cruxible-query-definition-v3"
    assert "pins" not in query.model_dump(mode="json")
    assert query.referenced_predicates == ("security.incident.name",)


def test_pinless_query_wire_restores_only_declared_defaults(resolver):
    from cruxible_client.contracts.query.definitions import QueryDefinition

    query = lower_query_spec(simple(), resolver)
    wire = render_query_definition(query)
    body = json.loads(wire)
    assert "pins" not in body
    assert "result_binding" not in body and "result_cardinality" not in body
    assert b'"tag"' not in wire
    restored = parse_query_definition(wire, path="query-definitions/test.authored.json")
    assert isinstance(restored, QueryDefinition)
    assert restored == query
    assert render_query_definition(restored) == wire
    assert query_definition_digest(restored) == query_definition_digest(query)


def test_typed_named_query_specs_fill_defaults_without_reintroducing_pins(resolver):
    from cruxible_client.contracts.query.definitions import QueryDefinitionSpec

    full = lower_query_spec(simple(), resolver)
    body = full.model_dump(mode="json")
    body.pop("result_shape")
    body.pop("dedupe")
    partial = QueryDefinitionSpec.model_validate(body)
    assert partial.model_dump(mode="json") == full.model_dump(mode="json")
    assert "pins" not in type(partial).model_fields
    accepted = QueryDefinitionInput(kind="query_definition", query_definition=body)
    assert isinstance(accepted.query_definition, QueryDefinitionSpec)
    assert query_definition_digest(accepted.query_definition) == query_definition_digest(full)


def _window(where):
    return QuerySpecInput.model_validate(
        {
            "query": "test.recent",
            "from": {"incident": "security.incident"},
            "fields": ["incident", "incident.window_start"],
            "where": where,
        }
    )


@pytest.mark.parametrize(
    "where,offset",
    [
        ("incident.window_start < now - 3d", -259200),
        ("incident.window_start < now - 72h", -259200),
        ("incident.window_start < now-4320m", -259200),
        ("incident.window_start >= now + 12h", 43200),
        ("now - 90s > incident.window_start", -90),
    ],
)
def test_now_takes_a_fixed_offset_held_in_seconds(where, offset, resolver, tree):
    query = lower_query_spec(_window(where), resolver)
    assert query.artifact_format == "cruxible-query-definition-v4"
    (time_ref,) = [
        ref for ref in (query.where.left, query.where.right) if ref.kind == "evaluation_time"
    ]
    assert time_ref.offset_seconds == offset
    assert time_ref.tag == "playbill-query-evaluation-time-ref-v2"
    # Stored, parsed and rendered back: one canonical form per offset.
    payload = lower_authoring_input(
        QueryDefinitionInput(kind="query_definition", query_definition=_window(where))
    )
    path, wire, digest = _render_non_procedure_member(payload, tree=tree)
    stored = parse_query_definition(wire, path=path)
    assert stored == query
    assert query_definition_digest(stored).tagged == digest
    assert lower_query_spec(query_spec_from_definition(stored), resolver) == query


def test_equal_offsets_are_one_definition_rendered_in_the_largest_unit(resolver):
    days = lower_query_spec(_window("incident.window_start < now - 3d"), resolver)
    hours = lower_query_spec(_window("incident.window_start < now - 72h"), resolver)
    assert query_definition_digest(days) == query_definition_digest(hours)
    assert query_spec_from_definition(hours).where.endswith(" < now - 3d")
    odd = lower_query_spec(_window("incident.window_start < now + 25h"), resolver)
    assert query_spec_from_definition(odd).where.endswith(" < now + 25h")


def test_an_unshifted_now_stays_a_v3_definition(resolver):
    for where in ("incident.window_start < now", "incident.window_start < now - 0d"):
        query = lower_query_spec(_window(where), resolver)
        assert query.artifact_format == "cruxible-query-definition-v3"
        assert b"offset_seconds" not in render_query_definition(query)


@pytest.mark.parametrize(
    "where,code,column",
    [
        ("incident.window_start < now - P3D", "filter_invalid", 31),
        ("incident.window_start < now - 3M", "time_offset_unit_unsupported", 31),
        ("incident.window_start < now - 1y", "time_offset_unit_unsupported", 31),
        ("incident.window_start < now - 2months", "time_offset_unit_unsupported", 31),
        ("incident.window_start < now - 2w", "time_offset_unit_unsupported", 31),
        ("incident.window_start < now - 3D", "time_offset_unit_unsupported", 31),
        ("incident.window_start < now - 36501d", "filter_invalid", 31),
        ("incident.window_start < now -", "filter_invalid", 30),
    ],
)
def test_offsets_take_fixed_length_units_only(where, code, column):
    with pytest.raises(QuerySpecError) as caught:
        parse_filter(where)
    assert caught.value.error_code == f"cruxible.query.{code}"
    assert caught.value.column == column
    if "M" in where or "y" in where.split("-")[-1]:
        assert "days" in str(caught.value)


def test_a_shifted_now_compares_only_with_a_timestamp(resolver):
    with pytest.raises(QuerySpecError) as caught:
        lower_query_spec(_window("incident.name < now - 3d"), resolver)
    assert caught.value.error_code == "cruxible.query.value_type_mismatch"


def test_the_format_follows_the_offset_both_ways(resolver):
    shifted = lower_query_spec(_window("incident.window_start < now - 3d"), resolver)
    body = shifted.model_dump(mode="json")
    with pytest.raises(ValidationError, match="cruxible-query-definition-v4"):
        type(shifted).model_validate({**body, "artifact_format": "cruxible-query-definition-v3"})
    plain = lower_query_spec(_window("incident.window_start < now"), resolver).model_dump(
        mode="json"
    )
    with pytest.raises(ValidationError, match="cruxible-query-definition-v3"):
        type(shifted).model_validate({**plain, "artifact_format": "cruxible-query-definition-v4"})


@pytest.mark.parametrize("expression", ["incident.name == 3d", "1abc == 3", "incident.name == - 3"])
def test_a_duration_or_sign_is_read_only_after_now(expression):
    with pytest.raises(QuerySpecError) as caught:
        parse_filter(expression)
    assert caught.value.error_code == "cruxible.query.filter_invalid"


@pytest.mark.parametrize(
    ("visible", "verdicts", "currency"),
    [
        ("current", ("supported",), ("current",)),
        ("held", ("stale", "supported"), ("current", "stale")),
        (
            "all",
            ("contradicted", "stale", "supported", "uncovered", "unresolved"),
            ("current", "not_applicable", "stale"),
        ),
    ],
)
def test_visible_policy_modes_lower_and_round_trip(resolver, tree, visible, verdicts, currency):
    spec = simple(visible=visible)
    query = lower_query_spec(spec, resolver)
    assert query.artifact_format == "cruxible-query-definition-v3"
    assert query.evaluation_policy.visible_verdicts == verdicts
    assert query.evaluation_policy.visible_currency == currency
    round_tripped = query_spec_from_definition(query)
    assert round_tripped.visible == visible
    assert lower_query_spec(round_tripped, resolver) == query
    payload = lower_authoring_input(
        QueryDefinitionInput(kind="query_definition", query_definition=spec)
    )
    path, wire, _digest = _render_non_procedure_member(payload, tree=tree)
    stored = parse_query_definition(wire, path=path)
    assert query_spec_from_definition(stored).visible == visible


def test_visible_all_saved_query_surfaces_contradicted_uncovered_and_unresolved(
    tmp_path: Path,
) -> None:
    """Saved queries with visible='all' surface contradicted, uncovered, and unresolved Claims."""
    from datetime import UTC, datetime, timedelta

    from cruxible_client.contracts.accepted_attestations import (
        attestation_path,
        render_accepted_attestation,
    )
    from cruxible_client.contracts.claim_attestations import claim_attestation_v2_envelope_digest
    from cruxible_client.contracts.compact_query import QueryRequest
    from cruxible_client.contracts.policies import (
        ClaimEvidenceAdmissionPolicy,
        ClaimEvidenceAdmissionRule,
    )
    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.discovery.compact_query import service_playbill_query
    from tests.core_support._support import initialize_local
    from tests.core_support._write_support import (
        KIND,
        REPORTS,
        SELF_SOURCE,
        caller,
        report_evidence,
        seed_write_vocabulary,
    )
    from tests.support.claim_types import claim_type as build_claim_type
    from tests.test_claims.test_claim_attestation_service import _request as _attestation
    from tests.test_indexes.test_resolution_contracts import _accept_tree

    def _ct(field: str, *, cardinality: str = "one", captured_only: bool = False) -> ClaimType:
        contract = REPORTS if captured_only else SELF_SOURCE
        return build_claim_type(
            predicate=f"{KIND}.{field}",
            allowed_subject_kinds=(KIND,),
            value_type={"type": "string"},
            cardinality=cardinality,
            permitted_roles=("observation",),
            evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
                rules=(
                    ClaimEvidenceAdmissionRule(
                        rule_id="source",
                        claim_roles=("observation",),
                        capture_contracts=(contract.identity.name,),
                        admission="direct",
                        subject_binding="exact_claim_subject",
                    ),
                ),
            ),
        )

    instance, owner = initialize_local(tmp_path)
    seed_write_vocabulary(
        instance,
        claim_types=(
            _ct("supported_field"),
            _ct("contradicted_field", cardinality="one", captured_only=True),
            _ct("unresolved_field", cardinality="many", captured_only=True),
            _ct("uncovered_field", cardinality="one", captured_only=True),
        ),
    )
    now = datetime.now(UTC)
    ws = tmp_path / "ws"
    ws.mkdir()
    write = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed verdicts and saved queries.",
                "full_ids": True,
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-1",
                        "field": "supported_field",
                        "value": "ok",
                    },
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-1",
                        "field": "contradicted_field",
                        "value": "bad",
                        "evidence": report_evidence(ws, "contradicted-anchor"),
                    },
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-1",
                        "field": "unresolved_field",
                        "value": "mixed",
                        "evidence": report_evidence(ws, "unresolved-anchor"),
                    },
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-1",
                        "field": "uncovered_field",
                        "value": "unbacked",
                    },
                ],
                "definitions": [
                    QueryDefinitionInput(
                        kind="query_definition",
                        query_definition=QuerySpecInput.model_validate(
                            {
                                "query": f"project.items_{mode}",
                                "from": {"item": KIND},
                                "fields": [
                                    "item",
                                    "item.supported_field",
                                    "item.contradicted_field",
                                    "item.unresolved_field",
                                    "item.uncovered_field",
                                    {"supported_verdict": "verdict(item.supported_field)"},
                                    {"contradicted_verdict": "verdict(item.contradicted_field)"},
                                    {"unresolved_verdict": "verdict(item.unresolved_field)"},
                                    {"uncovered_verdict": "verdict(item.uncovered_field)"},
                                ],
                                "visible": mode,
                            }
                        ),
                    ).model_dump(mode="json")
                    for mode in ("current", "held", "all")
                ],
            }
        ),
        caller=caller(),
    )
    assert write.status == "accepted", write
    now = datetime.now(UTC) + timedelta(minutes=1)
    by_predicate = {change.predicate: change.claim for change in write.changes if change.claim}
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    for predicate in (f"{KIND}.contradicted_field", f"{KIND}.unresolved_field"):
        envelope = _attestation(
            instance,
            owner,
            by_predicate[predicate],
            tmp_path,
            basis="examined_existing",
            stance="contradict",
            attested_at=now - timedelta(seconds=30),
        ).attestation
        digest = claim_attestation_v2_envelope_digest(envelope)
        tree[attestation_path(digest)] = render_accepted_attestation(envelope)
    _accept_tree(
        instance,
        owner,
        tree,
        timestamp=(now - timedelta(seconds=20)).strftime("%Y-%m-%dT%H:%M:%S.000000Z"),
        proposal_name="contradict-attestations",
    )

    def _wi1_row(mode: str) -> dict[str, object]:
        result = service_playbill_query(
            instance,
            request=QueryRequest(name=f"project.items_{mode}", evaluation_time=now),
        )
        return next(row for row in result.rows if row["item"] == "wi-1")

    for mode in ("current", "held"):
        row = _wi1_row(mode)
        assert row["supported_field"] == "ok"
        assert row["contradicted_field"] is None
        assert row["unresolved_field"] == []
        assert row["uncovered_field"] is None

    all_row = _wi1_row("all")
    assert all_row["supported_field"] == "ok"
    assert all_row["contradicted_field"] == "bad"
    assert all_row["unresolved_field"] == ["mixed"]
    assert all_row["uncovered_field"] == "unbacked"
    assert all_row["supported_verdict"] == "supported"
    assert all_row["contradicted_verdict"] == "contradicted"
    assert all_row["unresolved_verdict"] == ["unresolved"]
    assert all_row["uncovered_verdict"] == "uncovered"
    assert set(all_row["flags"]) >= {"contradicted", "uncovered"}  # type: ignore[arg-type]
