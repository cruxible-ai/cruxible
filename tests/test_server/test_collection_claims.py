"""F2.1 end-to-end single-valued list<T> collection Claims across SDK, wire, CLI, and stub."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from cruxible_client.authoring.sdk import Cruxible
from cruxible_client.authoring.world import WorldFieldValueRefused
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


def test_single_valued_collection_claim_end_to_end_across_sdk_wire_and_cli(
    env: tuple[Cruxible, PlaybillInstance, WriteCaller, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Case (a): single list<T> collection literal lands as one Claim with identical readback."""

    pb, instance, actor_caller, _workspace = env
    w = pb.world()

    # 1. World.define with list<string>, list<int>, and tuple input.
    draft = w.project.work_item.define(
        "wi-list-1",
        tags=["sec", "p0"],
        scores=(10, 20),
        stages=["alpha", "beta"],
    )
    outcome = draft.write(because="Seed collection Claims.")
    assert outcome.status == "accepted"

    w2 = pb.world()
    subj = w2.project.work_item["wi-list-1"]
    assert len(subj.tags) == 1
    assert subj.tags[0].value == ["sec", "p0"]
    assert len(subj.scores) == 1
    assert subj.scores[0].value == [10, 20]
    assert len(subj.stages) == 1
    assert subj.stages[0].value == ["alpha", "beta"]

    # Query and get readback preserve the exact Python list.
    rows = pb.query(KIND, where=[{"field": "subject_id", "eq": "wi-list-1"}], select=["tags"]).rows
    assert rows[0]["tags"] == ["sec", "p0"]
    card = pb.get(f"{KIND}/wi-list-1")
    assert isinstance(card.value, GetSubjectCard)
    tags_claim = next(item for item in card.value.claims if item.predicate == "tags")
    assert tags_claim.value == ["sec", "p0"]

    # 2. WorldSubject.edit and WorldSubject.set revise the single list Claim (including empty []).
    edit_out = subj.edit(tags=["updated"]).write(because="Revise tags via edit.")
    assert edit_out.status == "accepted"
    assert [v.value for v in pb.world().project.work_item["wi-list-1"].tags] == [["updated"]]

    empty_out = pb.world().project.work_item["wi-list-1"].set(tags=[], because="Clear tags.")
    assert empty_out.status == "accepted"
    assert [v.value for v in pb.world().project.work_item["wi-list-1"].tags] == [[]]

    # 3. Direct cx.set and batched wire WriteRequest (including CAS expect).
    set_out = pb.set(
        f"{KIND}/wi-list-1",
        "tags",
        ["wire-a", "wire-b"],
        expect=[[]],
        because="Set via cx.set with expect.",
    )
    assert set_out.status == "accepted"
    assert [v.value for v in pb.world().project.work_item["wi-list-1"].tags] == [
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
    assert [v.value for v in pb.world().project.work_item["wi-list-1"].tags] == [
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
    assert [v.value for v in pb.world().project.work_item["wi-list-1"].tags] == [
        ["cli-one", "cli-two"]
    ]


def test_cardinality_many_expansion_remains_distinct_from_collection_literal(
    env: tuple[Cruxible, PlaybillInstance, WriteCaller, Path],
) -> None:
    """Case (b): cardinality='many' fields expand list/tuple into one Claim per item."""

    pb, _instance, _actor_caller, _workspace = env
    w = pb.world()
    draft = w.project.work_item.define("wi-many-1", multi_tags=["m1", "m2"])
    assert draft.write(because="Create many-valued items.").status == "accepted"

    w2 = pb.world()
    subj = w2.project.work_item["wi-many-1"]
    assert sorted(str(v.value) for v in subj.multi_tags) == ["m1", "m2"]
    assert len(subj.multi_tags) == 2

    add_out = subj.add(multi_tags=("m3", "m4"), because="Add two more.")
    assert add_out.status == "accepted"
    w3 = pb.world()
    assert sorted(str(v.value) for v in w3.project.work_item["wi-many-1"].multi_tags) == [
        "m1",
        "m2",
        "m3",
        "m4",
    ]


def test_ordinary_string_starting_with_bracket_preserved_across_cli_and_sdk(
    env: tuple[Cruxible, PlaybillInstance, WriteCaller, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Case (c): strings starting with '[' stay plain strings on scalar string fields."""

    pb, instance, actor_caller, _workspace = env
    w = pb.world()

    # SDK World.define and WorldSubject.set preserve strings beginning with "[".
    draft = w.project.work_item.define("wi-bracket-1", title="[draft] keep literal")
    assert draft.write(because="Bracketed prose title.").status == "accepted"
    assert [v.value for v in pb.world().project.work_item["wi-bracket-1"].title] == [
        "[draft] keep literal"
    ]

    # Even valid JSON array syntax stays a plain string on a scalar string field.
    pb.set(f"{KIND}/wi-bracket-1", "title", '["a", "b"]', because="JSON-shaped string via SDK.")
    assert [v.value for v in pb.world().project.work_item["wi-bracket-1"].title] == ['["a", "b"]']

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
        readback = pb.world().project.work_item["wi-bracket-1"].title[0].value
        assert isinstance(readback, str) and readback == text


def test_list_refused_on_scalar_cardinality_one_across_world_sdk_and_wire(
    env: tuple[Cruxible, PlaybillInstance, WriteCaller, Path],
) -> None:
    """Case (d): lists are strictly refused on scalar cardinality='one' fields."""

    pb, instance, actor_caller, _workspace = env
    w = pb.world()

    # World refuses lists on scalar cardinality='one' fields before the wire.
    with pytest.raises(WorldFieldValueRefused, match="it holds one value"):
        w.project.work_item.define("wi-bad-1", title=["not", "allowed"])
    with pytest.raises(WorldFieldValueRefused, match="it holds one value"):
        w.project.work_item["wi-1"].set(title=["not", "allowed"], because="Bad.")
    with pytest.raises(WorldFieldValueRefused, match="it holds one value"):
        w.project.work_item["wi-1"].edit(status=["done"])
    # Unordered sets are also refused on list<T> collection fields.
    with pytest.raises(WorldFieldValueRefused, match="set has no order"):
        w.project.work_item["wi-1"].set(tags={"a", "b"}, because="Unordered set.")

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


def test_world_stub_emits_typed_collection_annotations_and_typechecks(
    env: tuple[Cruxible, PlaybillInstance, WriteCaller, Path], tmp_path: Path
) -> None:
    """F2.1: generated world.pyi types list<T> fields as collections and rejects scalars."""

    pb, _instance, _actor_caller, _workspace = env
    stub = pb.world().stub()
    assert "tags: list[str] | tuple[str, ...]" in stub
    assert "scores: list[int] | tuple[int, ...]" in stub
    assert "stages: list[Literal['alpha', 'beta']] | tuple[Literal['alpha', 'beta'], ...]" in stub

    pyright = shutil.which("pyright")
    if pyright is None:
        return
    project = tmp_path / "typecheck"
    project.mkdir()
    (project / "world.pyi").write_text(stub, encoding="utf-8")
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
        "from typing import TYPE_CHECKING, cast\n"
        "from cruxible_client import Cruxible\n"
        "if TYPE_CHECKING:\n"
        "    from world import World\n"
        "def run(cx: Cruxible) -> None:\n"
        '    w = cast("World", cx.world())\n'
        '    w.project.work_item.define("wi-x", tags=["a", "b"], scores=(1, 2), stages=["alpha"])\n'
        '    w.project.work_item["wi-1"].set(tags=["c"], because="ok")\n'
        '    w.project.work_item["wi-1"].edit(tags=("d",))\n',
        encoding="utf-8",
    )
    (project / "bad_scalar_on_list.py").write_text(
        "from typing import TYPE_CHECKING, cast\n"
        "from cruxible_client import Cruxible\n"
        "if TYPE_CHECKING:\n"
        "    from world import World\n"
        "def run(cx: Cruxible) -> None:\n"
        '    w = cast("World", cx.world())\n'
        '    w.project.work_item["wi-1"].set(tags="not-a-list", because="bad")\n',
        encoding="utf-8",
    )
    (project / "bad_list_on_scalar.py").write_text(
        "from typing import TYPE_CHECKING, cast\n"
        "from cruxible_client import Cruxible\n"
        "if TYPE_CHECKING:\n"
        "    from world import World\n"
        "def run(cx: Cruxible) -> None:\n"
        '    w = cast("World", cx.world())\n'
        '    w.project.work_item["wi-1"].set(title=["not-a-str"], because="bad")\n',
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
