"""F2.1 end-to-end single-valued list<T> collection Claims across SDK, wire, CLI, and stub."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from cruxible_client import Field, Subject
from cruxible_client.authoring.schema_stub import RenderedSchemaStub
from cruxible_client.authoring.sdk import Cruxible
from cruxible_client.contracts.errors import WriteRefusalError
from cruxible_client.contracts.get_reads import GetSubjectCard
from cruxible_client.contracts.policies import (
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
)
from cruxible_client.contracts.shapes import EnumType, IntType, ListType, StringType
from cruxible_client.contracts.write import (
    RetireRequest,
    SetChange,
    SetRequest,
    WriteOutcome,
    WriteRequest,
    as_write_request,
)
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.cli.main import cli
from cruxible_core.proposals.proposals import AuthenticatedActor
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.service.authoring.write_verbs import WriteCaller, service_playbill_write
from tests.core_support._write_support import (
    CLAIM_TYPES,
    KIND,
    SELF_SOURCE,
    _claim_type,
    seed_write_vocabulary,
)
from tests.support.claim_types import claim_type as build_claim_type

PREFIX = ["--server-url", "http://server", "--instance-id", "inst_collection"]


def _list_claim_type(field: str, value: ListType) -> Any:
    return build_claim_type(
        predicate=f"{KIND}.{field}",
        allowed_subject_kinds=(KIND,),
        value_type=value,
        cardinality="one",
        permitted_roles=("observation",),
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
            rules=(
                ClaimEvidenceAdmissionRule(
                    rule_id="source",
                    claim_roles=("observation",),
                    capture_contracts=(SELF_SOURCE.identity.name,),
                    admission="direct",
                    subject_binding="exact_claim_subject",
                ),
            )
        ),
    )


COLLECTION_CLAIM_TYPES = (
    *CLAIM_TYPES,
    _list_claim_type("tags", ListType(item=StringType(max_len=64), max_items=5)),
    _list_claim_type("scores", ListType(item=IntType(), max_items=5)),
    _list_claim_type("stages", ListType(item=EnumType(members=("alpha", "beta")), max_items=4)),
    _claim_type("multi_tags", value_type={"type": "string"}, cardinality="many"),
)


@pytest.fixture
def env(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> tuple[Cruxible, PlaybillInstance, WriteCaller, Path]:
    client, instance_id, _key = playbill_http
    actor = client.get(f"/api/v1/{instance_id}/whoami").json()["actor_id"]
    instance = get_playbill_manager().get(instance_id)
    seed_write_vocabulary(instance, actor_id=actor, claim_types=COLLECTION_CLAIM_TYPES)
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    pb = Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 9, 29, 12, tzinfo=UTC),
    )
    actor_caller = WriteCaller(
        actor=AuthenticatedActor(actor_id=actor), may_activate=True, may_approve=True
    )
    return pb, instance, actor_caller, workspace


class _CliServiceClient:
    def __init__(self, instance: PlaybillInstance, actor_caller: WriteCaller) -> None:
        self.instance = instance
        self.actor_caller = actor_caller

    def _answer(self, instance_id: str, request: Any) -> WriteOutcome:
        assert instance_id == "inst_collection"
        return service_playbill_write(
            self.instance, request=as_write_request(request), caller=self.actor_caller
        )

    def set(self, instance_id: str, *, request: SetRequest) -> WriteOutcome:
        return self._answer(instance_id, request)

    def retire(self, instance_id: str, *, request: RetireRequest) -> WriteOutcome:
        return self._answer(instance_id, request)

    def write(self, instance_id: str, *, request: WriteRequest) -> WriteOutcome:
        return self._answer(instance_id, request)


class _CollectionWorkItem(Subject):
    kind: ClassVar[str] = KIND
    slug: Annotated[str, Field(key=True)]
    tags: Annotated[list[str], Field(list_value=True)]
    scores: Annotated[list[int], Field(list_value=True)]
    stages: Annotated[list[Literal["alpha", "beta", "gamma"]], Field(list_value=True)]


def test_single_valued_collection_claim_end_to_end_across_sdk_wire_and_cli(
    env: tuple[Cruxible, PlaybillInstance, WriteCaller, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Case (a): single list<T> collection literal lands as one Claim with identical readback."""

    pb, instance, actor_caller, _workspace = env

    # 1. Create with list<string>, list<int>, and enum list collection literals.
    with pb.tx(because="Seed collection Claims.") as seed_tx:
        seed_tx.put(
            _CollectionWorkItem(
                slug="wi-list-1",
                tags=["sec", "p0"],
                scores=[10, 20],
                stages=["alpha", "beta"],
            )
        )
    assert seed_tx.receipt is not None and seed_tx.receipt.status == "accepted"

    subj = pb.get(f"{KIND}/wi-list-1")
    assert [v.value for v in subj.claims(f"{KIND}.tags")] == [["sec", "p0"]]
    assert [v.value for v in subj.claims(f"{KIND}.scores")] == [[10, 20]]
    assert [v.value for v in subj.claims(f"{KIND}.stages")] == [["alpha", "beta"]]

    # Query and get readback preserve the exact Python list.
    rows = pb.query(KIND, where=[{"field": "subject_id", "eq": "wi-list-1"}], select=["tags"]).rows
    assert rows[0]["tags"] == ["sec", "p0"]
    card = pb.get(f"{KIND}/wi-list-1")
    assert isinstance(card.value, GetSubjectCard)
    tags_claim = next(item for item in card.value.claims if item.predicate == "tags")
    assert tags_claim.value == ["sec", "p0"]

    # 2. cx.set revises the single list Claim (including empty []).
    edit_out = pb.set(f"{KIND}/wi-list-1", "tags", ["updated"], because="Revise tags.")
    assert edit_out.status == "accepted"
    assert [v.value for v in pb.get(f"{KIND}/wi-list-1").claims(f"{KIND}.tags")] == [["updated"]]

    empty_out = pb.set(f"{KIND}/wi-list-1", "tags", [], because="Clear tags.")
    assert empty_out.status == "accepted"
    assert [v.value for v in pb.get(f"{KIND}/wi-list-1").claims(f"{KIND}.tags")] == [[]]

    # 3. Direct cx.set and batched wire WriteRequest (including CAS expect).
    set_out = pb.set(
        f"{KIND}/wi-list-1",
        "tags",
        ["wire-a", "wire-b"],
        expect=[[]],
        because="Set via cx.set with expect.",
    )
    assert set_out.status == "accepted"
    assert [v.value for v in pb.get(f"{KIND}/wi-list-1").claims(f"{KIND}.tags")] == [
        ["wire-a", "wire-b"]
    ]

    wire_out = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Batch wire list update.",
            changes=(
                SetChange(
                    subject=f"{KIND}/wi-list-1",
                    field="tags",
                    value=["batched-1", "batched-2"],
                    expect=["wire-a", "wire-b"],
                ),
            ),
            surface="sdk",
        ),
        caller=actor_caller,
    )
    assert wire_out.status == "accepted"
    assert [v.value for v in pb.get(f"{KIND}/wi-list-1").claims(f"{KIND}.tags")] == [
        ["batched-1", "batched-2"]
    ]

    # Exceeding max_items refuses cleanly.
    with pytest.raises(WriteRefusalError) as too_many:
        pb.set(
            f"{KIND}/wi-list-1",
            "tags",
            ["1", "2", "3", "4", "5", "6"],
            because="Too many items.",
        )
    assert too_many.value.error_code == "cruxible.write.value_type_mismatch"
    assert "max_items 5" in str(too_many.value)

    # 4. CLI `cruxible set` parses JSON array ONLY when target ClaimType is a collection.
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "context.json"))
    cli_client = _CliServiceClient(instance, actor_caller)
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: cli_client)
    runner = CliRunner()
    res = runner.invoke(
        cli,
        [
            *PREFIX,
            "set",
            f"{KIND}/wi-list-1",
            "tags",
            '["cli-one", "cli-two"]',
            "--because",
            "Set collection via CLI.",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output[res.output.index("{") :])
    assert payload["status"] == "accepted"
    assert payload["changes"][0]["after"] == ["cli-one", "cli-two"]
    assert [v.value for v in pb.get(f"{KIND}/wi-list-1").claims(f"{KIND}.tags")] == [
        ["cli-one", "cli-two"]
    ]


def test_cardinality_many_expansion_remains_distinct_from_collection_literal(
    env: tuple[Cruxible, PlaybillInstance, WriteCaller, Path],
) -> None:
    """Case (b): cardinality='many' fields store one Claim per item."""

    pb, _instance, _actor_caller, _workspace = env
    with pb.tx(because="Create many-valued items.") as many_tx:
        many_tx.put_raw(KIND, "wi-many-1", multi_tags=["m1", "m2"])
    assert many_tx.receipt is not None and many_tx.receipt.status == "accepted"

    claims = pb.get(f"{KIND}/wi-many-1").claims(f"{KIND}.multi_tags")
    assert sorted(str(v.value) for v in claims) == ["m1", "m2"]
    assert len(claims) == 2

    with pb.tx(because="Add two more.") as add_tx:
        add_tx.update_raw(KIND, "wi-many-1", multi_tags=["m3", "m4"])
    assert add_tx.receipt is not None and add_tx.receipt.status == "accepted"
    assert sorted(
        str(v.value) for v in pb.get(f"{KIND}/wi-many-1").claims(f"{KIND}.multi_tags")
    ) == ["m1", "m2", "m3", "m4"]


def test_ordinary_string_starting_with_bracket_preserved_across_cli_and_sdk(
    env: tuple[Cruxible, PlaybillInstance, WriteCaller, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Case (c): strings starting with '[' stay plain strings on scalar string fields."""

    pb, instance, actor_caller, _workspace = env

    with pb.tx(because="Bracketed prose title.") as bracket_tx:
        bracket_tx.put_raw(KIND, "wi-bracket-1", title="[draft] keep literal")
    assert bracket_tx.receipt is not None and bracket_tx.receipt.status == "accepted"
    assert [v.value for v in pb.get(f"{KIND}/wi-bracket-1").claims(f"{KIND}.title")] == [
        "[draft] keep literal"
    ]

    # Even valid JSON array syntax stays a plain string on a scalar string field.
    pb.set(f"{KIND}/wi-bracket-1", "title", '["a", "b"]', because="JSON-shaped string via SDK.")
    assert [v.value for v in pb.get(f"{KIND}/wi-bracket-1").claims(f"{KIND}.title")] == [
        '["a", "b"]'
    ]

    # CLI `cruxible set` on a scalar string field preserves BOTH forms as plain strings.
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "context.json"))
    cli_client = _CliServiceClient(instance, actor_caller)
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: cli_client)
    runner = CliRunner()
    for text in ("[triage] pending review", '["not", "a", "list"]'):
        res = runner.invoke(
            cli,
            [
                *PREFIX,
                "set",
                f"{KIND}/wi-bracket-1",
                "title",
                text,
                "--because",
                "Bracketed string via CLI.",
                "--json",
            ],
        )
        assert res.exit_code == 0, res.output
        assert json.loads(res.output[res.output.index("{") :])["changes"][0]["after"] == text
        readback = pb.get(f"{KIND}/wi-bracket-1").claims(f"{KIND}.title")[0].value
        assert isinstance(readback, str) and readback == text


def test_list_refused_on_scalar_cardinality_one_across_sdk_and_wire(
    env: tuple[Cruxible, PlaybillInstance, WriteCaller, Path],
) -> None:
    """Case (d): lists are strictly refused on scalar cardinality='one' fields."""

    pb, instance, actor_caller, _workspace = env

    # Direct cx.set and batched wire WriteRequest refuse lists on scalar string & enum fields.
    with pytest.raises(WriteRefusalError) as scalar_str:
        pb.set(f"{KIND}/wi-1", "title", ["not", "allowed"], because="Wire scalar string refusal.")
    assert scalar_str.value.error_code == "cruxible.write.value_type_mismatch"

    enum_refusal = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Wire scalar enum refusal.",
            changes=(SetChange(subject=f"{KIND}/wi-1", field="status", value=["done"]),),
            surface="sdk",
        ),
        caller=actor_caller,
    )
    assert enum_refusal.refused
    assert enum_refusal.refusal is not None
    assert enum_refusal.refusal.code == "cruxible.write.value_type_mismatch"


def test_schema_stub_emits_typed_collection_annotations_and_typechecks(
    env: tuple[Cruxible, PlaybillInstance, WriteCaller, Path], tmp_path: Path
) -> None:
    """F2.1: generated schema.py types list<T> fields as collections and rejects scalars."""

    pb, _instance, _actor_caller, _workspace = env
    rendered = pb.stub()
    assert isinstance(rendered, RenderedSchemaStub) and rendered.types_text is not None
    stub = rendered.types_text
    assert "tags: list[str]" in stub
    assert "scores: list[int]" in stub
    assert "stages: list[Literal[" in stub or "stages: list[" in stub

    pyright = shutil.which("pyright")
    if pyright is None:
        return
    project = tmp_path / "typecheck"
    project.mkdir()
    (project / "schema.py").write_text(rendered, encoding="utf-8")
    (project / "schema_types.py").write_text(stub, encoding="utf-8")
    (project / "pyrightconfig.json").write_text(
        json.dumps(
            {
                "extraPaths": [
                    str(project),
                    str(Path("packages/cruxible-client/src").resolve()),
                ],
                "pythonPath": sys.executable,
                "typeCheckingMode": "basic",
            }
        ),
        encoding="utf-8",
    )
    (project / "good.py").write_text(
        "from schema import WorkItemPatch\n"
        'p: WorkItemPatch = {"tags": ["a", "b"], "scores": [1, 2], "stages": ["alpha"]}\n',
        encoding="utf-8",
    )
    (project / "bad_scalar_on_list.py").write_text(
        'from schema import WorkItemPatch\np: WorkItemPatch = {"tags": "not-a-list"}\n',
        encoding="utf-8",
    )
    (project / "bad_list_on_scalar.py").write_text(
        'from schema import WorkItemPatch\np: WorkItemPatch = {"title": ["not-a-str"]}\n',
        encoding="utf-8",
    )
    good = subprocess.run(
        [pyright, "-p", str(project), "--outputjson", str(project / "good.py")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert good.returncode == 0, good.stdout + good.stderr
    bad1 = subprocess.run(
        [pyright, "-p", str(project), "--outputjson", str(project / "bad_scalar_on_list.py")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad1.returncode != 0, bad1.stdout + bad1.stderr
    bad2 = subprocess.run(
        [pyright, "-p", str(project), "--outputjson", str(project / "bad_list_on_scalar.py")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad2.returncode != 0, bad2.stdout + bad2.stderr
