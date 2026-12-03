"""Guardrail: every kind ``get`` resolves, crossed with every detail it allows, answers.

Each (kind, detail) pair ``GET_DETAILS_BY_KIND`` admits must return a result
or a coded refusal (a ``CoreError``), never an uncaught exception. A run's
bare ``RUN-`` identity once reached ``_name`` under ``detail="proof"`` and
raised IndexError; this reads every pair over real worlds so a new kind or a
new detail cannot ship with the same hole.
"""

from __future__ import annotations

from typing import Any

import pytest
from tests.test_service.test_get_reads import world  # noqa: F401
from tests.test_service.test_operational_credentials import credential_world  # noqa: F401
from tests.test_service.test_operational_get import prediction_world  # noqa: F401
from tests.test_service.test_procedure_run_reads import run_world  # noqa: F401

from cruxible_client.contracts.get_reads import GET_DETAILS_BY_KIND, GetRequest
from cruxible_client.errors import CoreError as ClientCoreError
from cruxible_core.errors import CoreError
from cruxible_core.service.discovery.get import service_playbill_get
from cruxible_core.service.discovery.orient import service_playbill_orient
from cruxible_core.storage.cas import BodyAccessContext

_ACCESS = BodyAccessContext(principal_id="reader", can_read_body=False)
_TABLES = {
    "claim": ("claims", "Claim:"),
    "subject": ("subjects", "Subject:"),
    "claim_type": ("claim_types", ""),
    "document": ("documents", ""),
    "procedure": ("procedures", ""),
    "query": ("query_definitions", ""),
    "capture_contract": ("capture_contracts", ""),
    "trigger": ("triggers", ""),
    "subject_kind": ("subject_kinds", ""),
    "line": ("lines", ""),
    "resolution_contract": ("resolution_contracts", ""),
    "mandate": ("procedure_mandates", ""),
    "provider": ("providers", ""),
}
_REF_FORMS = {
    "claim": lambda identity: identity.removeprefix("Claim:"),
    "subject": lambda identity: identity.removeprefix("Subject:"),
    "claim_type": lambda identity: identity,
    "document": lambda identity: "Document:" + identity.removeprefix("document:"),
    "procedure": lambda identity: identity,
    "query": lambda identity: "query:" + identity.removeprefix("QueryDefinition:"),
    "capture_contract": lambda identity: identity,
    "trigger": lambda identity: identity,
    "subject_kind": lambda identity: identity,
    "line": lambda identity: identity,
    "resolution_contract": lambda identity: identity,
    "mandate": lambda identity: "Mandate:" + identity.removeprefix("ProcedureMandate:"),
    "provider": lambda identity: identity,
}


def _refs(instance: Any) -> dict[str, str]:
    found: dict[str, str] = {"file": "file:notes"}
    with instance.bind_accepted_projection(instance.accepted_coordinate()) as projection:
        connection = projection.typed.connection
        for kind, (table, _prefix) in _TABLES.items():
            row = connection.execute(f"SELECT identity FROM {table} ORDER BY identity").fetchone()
            if row is not None:
                found[kind] = _REF_FORMS[kind](str(row[0]))
        capture = connection.execute("SELECT capture_digest FROM captures").fetchone()
        if capture is not None:
            found["capture"] = f"Capture:{capture[0]}"
    principals = instance.accepted_history()[-1].principals.principals
    if principals:
        found["principal"] = f"Principal:{principals[0].principal_id}"
    found["approval_policy"] = "ApprovalPolicy:instance"
    found["procedure_runtime_policy"] = "ProcedureRuntimePolicy:instance"
    runs = service_playbill_orient(instance, section="runs").runs or ()
    if runs:
        found["procedure_run"] = f"ProcedureRun:{runs[0].run}"
    return found


@pytest.fixture(scope="module")
def refs(world, credential_world, prediction_world, run_world):  # type: ignore[no-untyped-def]  # noqa: F811
    by_kind: dict[str, tuple[Any, str]] = {}
    instances = [
        world["instance"],
        credential_world[0],
        prediction_world[0],
        run_world[0],
    ]
    for instance in instances:
        for kind, ref in _refs(instance).items():
            by_kind.setdefault(kind, (instance, ref))
    by_kind["proposal"] = (world["instance"], world["pending"])
    return by_kind


# Read over its own world below; a note over tests/test_cli/test_playbill_notes.py.
_OWN_WORLD = frozenset({"subject_kind", "contract", "capability", "runbook", "note", "source"})


def test_every_get_kind_has_a_reference_in_the_matrix(refs) -> None:  # type: ignore[no-untyped-def]
    assert set(refs) | _OWN_WORLD == set(GET_DETAILS_BY_KIND)


@pytest.mark.parametrize("historical", [False, True])
def test_every_subject_kind_detail_answers_or_refuses_coded(  # type: ignore[no-untyped-def]
    tmp_path, historical
) -> None:
    from tests.core_support._support import initialize_local
    from tests.test_service.test_subject_kinds import accept

    from cruxible_client.authoring.examples import AUTHORING_EXAMPLE_FACTORIES
    from cruxible_client.contracts.authoring.inputs import lower_authoring_input

    instance, _owner = initialize_local(tmp_path)
    accept(instance, lower_authoring_input(AUTHORING_EXAMPLE_FACTORIES["subject-kind"]()))
    history = instance.accepted_history()
    at = history[-2].oid if historical else None
    for detail in GET_DETAILS_BY_KIND["subject_kind"]:
        try:
            result = service_playbill_get(
                instance,
                request=GetRequest(ref="SubjectKind:project.work_item", detail=detail, at=at),
                access=_ACCESS,
            )
        except (CoreError, ClientCoreError):
            continue
        assert (result.kind, result.detail) == ("subject_kind", detail)


@pytest.mark.parametrize("historical", [False, True])
def test_every_contract_detail_answers_or_refuses_coded(  # type: ignore[no-untyped-def]
    tmp_path, historical
) -> None:
    from tests.test_authoring.test_contract_authoring import accept_contract_world

    instance = accept_contract_world(tmp_path)
    history = instance.accepted_history()
    at = history[-2].oid if historical else None
    for detail in GET_DETAILS_BY_KIND["contract"]:
        try:
            result = service_playbill_get(
                instance,
                request=GetRequest(ref="Contract:security.epss-row@1", detail=detail, at=at),
                access=_ACCESS,
            )
        except (CoreError, ClientCoreError):
            continue
        assert (result.kind, result.detail) == ("contract", detail)


@pytest.mark.parametrize("historical", [False, True])
def test_every_capability_detail_answers_or_refuses_coded(  # type: ignore[no-untyped-def]
    tmp_path, historical
) -> None:
    from tests.test_capabilities.test_capability_artifacts import _accept as accept_capability
    from tests.test_capabilities.test_capability_artifacts import _capability, _world

    instance, owner = _world(tmp_path)
    accept_capability(instance, owner, _capability(2, description="Second wording."))
    history = instance.accepted_history()
    at = history[-2].oid if historical else None
    for detail in GET_DETAILS_BY_KIND["capability"]:
        try:
            result = service_playbill_get(
                instance,
                request=GetRequest(ref="Capability:acme.match@1", detail=detail, at=at),
                access=_ACCESS,
            )
        except (CoreError, ClientCoreError):
            continue
        assert (result.kind, result.detail) == ("capability", detail)


@pytest.mark.parametrize("historical", [False, True])
def test_every_runbook_detail_answers_or_refuses_coded(  # type: ignore[no-untyped-def]
    tmp_path, historical
) -> None:
    from tests.support.runbooks import SETTLE, author_runbook, runbook_world

    instance, _root = runbook_world(tmp_path)
    author_runbook(instance, "test.rb", [{"line": SETTLE}, {"action": "evidence.sweep"}])
    history = instance.accepted_history()
    at = history[-2].oid if historical else None
    for detail in GET_DETAILS_BY_KIND["runbook"]:
        try:
            result = service_playbill_get(
                instance,
                request=GetRequest(ref="Runbook:test.rb", detail=detail, at=at),
                access=_ACCESS,
            )
        except (CoreError, ClientCoreError):
            continue
        assert (result.kind, result.detail) == ("runbook", detail)


@pytest.mark.parametrize("historical", [False, True])
def test_every_source_detail_answers_or_refuses_coded(  # type: ignore[no-untyped-def]
    tmp_path, historical
) -> None:
    from tests.core_support._support import initialize_local
    from tests.test_service.test_subject_kinds import accept

    from cruxible_client.contracts.authoring.inputs import SourceInput, lower_authoring_input
    from cruxible_client.contracts.sources import WorkspaceSourceSpec

    instance, _owner = initialize_local(tmp_path)
    accept(
        instance,
        lower_authoring_input(
            SourceInput(
                kind="source",
                source_id="doc-guide.md",
                spec=WorkspaceSourceSpec(root="default", path="docs/guide.md"),
                media_type="text/markdown",
            )
        ),
    )
    history = instance.accepted_history()
    at = history[-2].oid if historical else None
    for detail in GET_DETAILS_BY_KIND["source"]:
        try:
            result = service_playbill_get(
                instance,
                request=GetRequest(ref="Source:doc-guide.md", detail=detail, at=at),
                access=_ACCESS,
            )
        except (CoreError, ClientCoreError):
            continue
        assert (result.kind, result.detail) == ("source", detail)


@pytest.mark.parametrize(
    ("kind", "detail"),
    [(kind, detail) for kind, details in GET_DETAILS_BY_KIND.items() for detail in details],
)
@pytest.mark.parametrize("historical", [False, True])
def test_every_kind_and_detail_answers_or_refuses_coded(refs, kind, detail, historical) -> None:  # type: ignore[no-untyped-def]
    if kind in _OWN_WORLD:
        return
    instance, ref = refs[kind]
    history = instance.accepted_history()
    at = history[-2].oid if historical and len(history) > 1 else None
    fields: dict[str, Any] = {"ref": ref, "detail": detail, "at": at}
    if detail == "body":
        fields["range"] = {"start": 0, "end": 16}

    try:
        result = service_playbill_get(
            instance, request=GetRequest.model_validate(fields), access=_ACCESS
        )
    except (CoreError, ClientCoreError):
        return
    assert result.kind == kind
    assert result.detail == detail
