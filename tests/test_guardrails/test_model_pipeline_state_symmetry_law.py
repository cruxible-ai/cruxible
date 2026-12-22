"""dev.law/model-pipeline-state-symmetry at the high-level Python SDK boundary."""

import ast
import json
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, ClassVar
from unittest.mock import Mock

import pytest

from cruxible_client import Cruxible, Field, Read, Ref, Subject
from cruxible_client.authoring.pipeline_staging import _model_scope

_ROOT = Path(__file__).resolve().parents[2]
_SRC = _ROOT / "packages/cruxible-client/src"
_AUTHORING = _SRC / "cruxible_client/authoring"

# Inventory by qualified method AND argument. A new method cannot borrow a
# classification just because its parameter has a familiar spelling.
_MODEL = {
    "Cruxible.target": "model_or_kind fields key replaces",
    "Cruxible.state_input": "claim_type model field fields subject subject_kind",
    "Cruxible.note": "about",
    "Cruxible.link": "about guides",
    "Cruxible.set": "subject field based_on value expect",
    "Cruxible.add": "subject field based_on value",
    "Cruxible.rebind": "claim",
    "Cruxible.repin": "targets from_upstream",
    "Cruxible.retire": "target expect",
    "Cruxible.query": "kind where select follow order_by",
    "Cruxible.list": "model where filters",
    "Cruxible.get": "ref subject_id",
    "Cruxible.next": "ref",
    "Cruxible.orient": "kind",
    "Cruxible.attest": "claim field",
    "Cruxible.duplicates": "kind",
    "Cruxible.audit": "claim_type_identities subject_kinds",
    "Tx.schema": "models",
    "Tx.note": "about",
    "Tx.put": "record cite_by_field based_on",
    "Tx.update": "model_or_ref subject_id subject_id_or_patch fields based_on",
    "Tx.add_member": "model_or_ref subject_id subject_id_or_field field field_or_value based_on",
    "Tx.remove_member": "model_or_ref subject_id subject_id_or_field field field_or_value",
    "Tx.retire": "model subject_id field",
    "Tx.rebind": "target",
    "Tx.repin": "targets from_upstream",
    "Tx.stage": "allow_create scope",
    "Tx.renew_mandate": "scope subject_creation allow_create",
    "Tx.migrate_claim_type": "predicate field allowed_subject_kinds from_model",
    "Tx.retire_claim_type": "predicate field",
    "Read.__call__": "model_or_claim_type fields subject subject_kind",
    "Emit": "model_or_kind fields key replaces",
    "Pipeline.plan": "allow_create scope",
    "Subject.emit": "fields key replaces",
    "Subject.ref_for": "subject_id",
    "Subject.claims": "field",
    "Subject.proof": "field",
    "Ref.__new__": "ref_or_kind subject_id",
    "Ref.__init__": "ref_or_kind subject_id",
    "ref": "model subject_id",
}

_EXEMPT = {
    # Dynamic escape hatches have no model.
    "raw": {
        "Tx.put_raw": "kind subject_id fields extra_fields based_on",
        "Tx.update_raw": "kind subject_id fields extra_fields based_on",
    },
    # Addresses, wire contracts and history filters on arbitrary artifacts.
    "transport": {
        "Cruxible.verify_evidence": "ref",
        "Cruxible.predictions": "claim",
        "Cruxible.get": "field",
        "Cruxible.query": "spec",
        "Cruxible.backlinks": "ref",
        "Ref.__new__": "target",
        "Ref.__init__": "target",
        "Cruxible.coverage": "targets",
    },
    "sql": {"Cruxible.sql": "query"},
    "named artifacts": {
        "Cruxible.state_input": "query",
        "Read.query": "query_name",
        "Cruxible.accepted_procedure": "procedure",
        "Cruxible.pipeline": "capture_contract",
        "Pipeline.__init__": "capture_contract",
        "Read.file": "capture_contract",
        "Read.source": "capture_contract",
        "Cruxible.file_input": "capture_contract",
        "Cruxible.files_input": "capture_contract",
        "Cruxible.source_input": "capture_contract",
        "Cruxible.admit_source_capture": "capture_contract",
        "Tx.stage": "provider",
        "Pipeline.plan": "provider",
    },
    # File row types, parameter labels, switches, credentials and connection targets.
    "unmodeled": {
        "Cruxible.connect": "target",
        "Cruxible.file_input": "model",
        "Cruxible.files_input": "model",
        "Read.file": "model",
        "Read.__call__": "subject_param",
        "Cruxible.state_input": "subject_param",
        "Cruxible.pipeline": "update_claim_type_evidence",
        "Pipeline.__init__": "update_claim_type_evidence",
        "Pipeline.plan": "cli_target",
        "Pipeline.write_types": "cli_target",
        "Tx.renew_mandate": "preserve_scope subjects",
        "Cruxible.signer": "key",
        "Cruxible.attestation_signer": "key",
        "Subject.__init__": "key",
    },
}

# Fail closed even for a new spelling like "dimension". Keep ordinary option
# names separate from the qualified selector inventory. A parameter annotated
# as a model or selector always requires classification regardless of spelling.
_OPTIONS = frozenset(
    """
accept access_profile all all_files all_stale allow_value_changed anchor at because
bindings body budgets byte_range capture cardinality carry_lines carry_unspecified citation
cite claims client clock cls code contains contend content context contract coordinate create
create_key cursor cx cx_or_fn cx_or_name decoding_limits default_role dependency_wheels
description detail dispositions dry_run enable env_file evaluation_time evidence expect
expect_absent expect_existing expect_new expires expires_at expiring_within extras file
findings fn fn_name force from_capture from_run from_step generation glob grants
hard_caps heading heading_path id include_claimed include_derived include_retired input_overrides
inputs instance instance_id isolated item_id keep_citations kwargs lease_token limit line_name
lines localns lock logical_source mandate mandate_name max_age max_bytes max_files max_rows
media_type member_descriptions members name observation observed_at offline on_oversized
on_stale on_unavailable on_unavailable_delta only_observed_sources operation optional ordered
origins out output outputs owner_tx_id param parameters params patch path path_or_name path_param
pending_definitions pending_key permitted_roles pipeline policy prediction preview previews
principal_id proposal_id proposal_name provider_name range rationale raw reason receipt records
refusals renew_mandate replace replace_mandate role run_id schedule section self signer
since_result_digest skip_workspace_scan snapshot snapshot_id snapshot_replace snapshot_section
source source_id spec_or_path stance status steps suspended terminal_record_digest terminal_run_id
text timeout_ms token trigger_event trigger_name ttl_seconds under unlink uri valid_from valid_until
value wheel_source wheelhouse whole with_claims workspace
""".split()
)


def _selectors(path: Path) -> set[str]:
    found = set()
    tree = ast.parse(path.read_text())
    for owner in tree.body:
        if isinstance(owner, ast.ClassDef) and owner.name in {
            "Cruxible",
            "Tx",
            "_ReadFactory",
            "Pipeline",
            "Subject",
            "Ref",
        }:
            prefix = ("Read" if owner.name == "_ReadFactory" else owner.name) + "."
            # Include overloads nested in TYPE_CHECKING branches.
            methods = [
                m for m in owner.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
            ]
            for branch in owner.body:
                if isinstance(branch, ast.If):
                    methods.extend(
                        m
                        for m in (*branch.body, *branch.orelse)
                        if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
                    )
        elif isinstance(owner, ast.FunctionDef) and owner.name in {"Emit", "Derive", "ref"}:
            prefix, methods = "", [owner]
        else:
            continue
        for method in methods:
            if method.name.startswith("_") and method.name not in {
                "__call__",
                "__init__",
                "__new__",
            }:
                continue
            args = method.args
            for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg):
                if arg is None or arg.arg.startswith("_"):
                    continue
                annotation = ast.unparse(arg.annotation) if arg.annotation else ""
                if arg.arg not in _OPTIONS or re.search(
                    r"_KindSelector|_PredicateSelector|_WriteValueInput|type\[Subject|\bRef\["
                    r"|SubjectRef|ClaimTypeRef|ClaimRef|SlotRef|WriteExpect",
                    annotation,
                ):
                    found.add(f"{prefix}{method.name}.{arg.arg}")
    return found


def test_selector_inventory() -> None:
    observed = set().union(
        *(
            _selectors(_AUTHORING / f"{module}.py")
            for module in ("sdk", "tx", "pipeline", "pipeline_staging", "schema")
        )
    )
    classified = [
        f"{method}.{arg}"
        for group in (_MODEL, *_EXEMPT.values())
        for method, args in group.items()
        for arg in args.split()
    ]
    assert len(classified) == len(set(classified))
    assert observed == set(classified)


class Record(Subject):
    kind: ClassVar[str] = "sample.record"
    title: Annotated[str, Field(predicate="sample.caption")]
    owner: Annotated[str, Field(predicate="sample.contact")]


class Other(Subject):
    kind: ClassVar[str] = "sample.other"
    label: Annotated[str, Field(predicate="sample.caption")]


@pytest.fixture
def cx(tmp_path: Path) -> Cruxible:
    return Cruxible(
        client=Mock(),
        instance_id="test",
        workspace=tmp_path,
        access_profile=Mock(),
        clock=lambda: datetime(2026, 12, 1, tzinfo=UTC),
    )


class Sent(Exception):
    """Stop precisely at the transport boundary."""


def test_equivalent_requests(cx: Cruxible) -> None:
    typed = Ref(Record, "one")
    for method, raw, model in [
        ("orient", {"kind": "sample.record"}, {"kind": Record}),
        ("duplicates", {"kind": "sample.record"}, {"kind": Record}),
        (
            "audit",
            dict(
                subject_kinds=("sample.record",),
                claim_type_identities=("ClaimType:sample.caption",),
            ),
            dict(subject_kinds=(Record,), claim_type_identities=((Other, "label"),)),
        ),
        (
            "query",
            dict(
                kind="sample.record",
                where=[{"field": "sample.caption", "eq": "a"}],
                select=["sample.caption"],
                order_by=["sample.caption"],
                follow=[("sample.contact", "person"), {"field": "sample.contact", "as": "contact"}],
            ),
            dict(
                kind=Record,
                where=[{"field": (Record, "title"), "eq": "a"}],
                select=[(Other, "label")],
                order_by=[(Record, "title")],
                follow=[
                    ((Record, "owner"), "person"),
                    {"field": (Record, "owner"), "as": "contact"},
                ],
            ),
        ),
        *[
            (
                op,
                dict(
                    subject="sample.record/one",
                    field="sample.caption",
                    value="a",
                    based_on=["sample.other/two#sample.caption"],
                    because="Change title",
                ),
                dict(
                    subject=typed,
                    field=field,
                    value="a",
                    based_on=(Ref(Other, "two"), "label"),
                    because="Change title",
                ),
            )
            for op in ("set", "add")
            for field in ("title", (Record, "title"))
        ],
        (
            "set",
            dict(
                subject="sample.record/one",
                field="sample.caption",
                value="a",
                based_on=["sample.other/two#sample.caption"],
                because="Change title",
            ),
            dict(
                subject=typed,
                field="title",
                value="a",
                based_on=[(Other(id="two", label="x"), "label")],
                because="Change title",
            ),
        ),
        (
            "set",
            dict(
                subject="sample.record/one",
                field="sample.contact",
                value=["sample.other/two"],
                expect="sample.other/one",
                because="Change owners",
            ),
            dict(
                subject=typed,
                field="owner",
                value=[Ref(Other, "two")],
                expect=Ref(Other, "one"),
                because="Change owners",
            ),
        ),
        (
            "retire",
            dict(
                target="sample.record/one#sample.caption",
                expect="sample.other/two",
                because="Retire title",
            ),
            dict(
                target=(typed, "title"),
                expect=Ref(Other, "two"),
                because="Retire title",
            ),
        ),
        (
            "repin",
            dict(
                targets=["sample.record/one#sample.caption"],
                from_upstream="sample.other/two#sample.caption",
                because="Repin caption",
            ),
            dict(
                targets=(typed, "title"),
                from_upstream=(Ref(Other, "two"), "label"),
                because="Repin caption",
            ),
        ),
    ]:
        transport = getattr(
            cx._client,
            "write" if method in ("set", "add", "retire") else method,
        )
        transport.side_effect = Sent
        for kwargs in (raw, model):
            with pytest.raises(Sent):
                getattr(cx, method)(**kwargs)
        assert transport.call_args_list[-2] == transport.call_args_list[-1]

    write_calls: list[object] = []

    def _capture_write(request: object) -> None:
        write_calls.append(request)
        raise Sent

    cx._write = _capture_write  # type: ignore[method-assign]
    for method, raw, model in [
        (
            "note",
            dict(
                file="notes.md",
                heading="Summary",
                text="Body",
                about=["sample.record/one"],
                because="Record note",
            ),
            dict(
                file="notes.md",
                heading="Summary",
                text="Body",
                about=[typed],
                because="Record note",
            ),
        ),
        (
            "link",
            dict(source="notes.md#Summary", about=["sample.record/one"], because="Link note"),
            dict(source="notes.md#Summary", about=[typed], because="Link note"),
        ),
        (
            "rebind",
            dict(claim="sample.record/one#sample.caption", file="notes.md#Body", because="Rebind"),
            dict(claim=(typed, "title"), file="notes.md#Body", because="Rebind"),
        ),
    ]:
        (cx._workspace_root / "notes.md").write_text("# Summary\n\nBody\n")
        for kwargs in (raw, model):
            with pytest.raises(Sent):
                getattr(cx, method)(**kwargs)
        assert write_calls[-2] == write_calls[-1]


def test_read_and_scope_parity() -> None:
    assert Read((Record, "title"), subject_kind=Record, subject="one") == Read(
        "sample.caption", subject_kind="sample.record", subject="one"
    )
    assert Read(Record, subject=Ref(Record, "one")) == Read(Record, subject="one")
    assert Read((Record, "title"), subject=Ref(Record, "one")) == Read(
        "sample.caption", subject_kind="sample.record", subject="one"
    )
    assert Read((Other, "label")) == Read("sample.caption")
    assert Cruxible.state_input(claim_type=(Record, "title"), subject_kind=Record) == (
        Cruxible.state_input(claim_type="sample.caption", subject_kind="sample.record")
    )
    for selector in ((Record, "title"), (Ref(Other, "one"), "label")):
        entry = {"claim_type": selector, "changes": {"create": {"basis": ["extracted"]}}}
        assert _model_scope([entry]) == ({**entry, "claim_type": "sample.caption"},)
        assert entry["claim_type"] == selector
    with pytest.raises(TypeError, match="sequence"):
        _model_scope("preserve")

    from cruxible_client.authoring.pipeline import _resolve_scope_option

    mode, resolved = _resolve_scope_option(
        Mock(),
        [{"claim_type": (Record, "title"), "changes": {"create": {"basis": ["extracted"]}}}],
        default_mode="from_pipeline",
        preserved_mandate=None,
    )
    assert mode == "explicit" and resolved[0].claim_type == "sample.caption"
    with pytest.raises(TypeError, match="Record.*absent.*available fields: title, owner"):
        _resolve_scope_option(
            Mock(),
            [{"claim_type": (Record, "absent")}],
            default_mode="from_pipeline",
            preserved_mandate=None,
        )


def test_transaction_selectors_match_accepted_identities(
    cx: Cruxible, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Inspect the exact lookup that feeds dependent discovery and dispositions.
    # The client integration tests compare complete dry-run receipts.
    lookup = Mock(side_effect=Sent)
    monkeypatch.setattr(
        "cruxible_client.authoring.claim_type_migrations._ensure_accepted_claim_type", lookup
    )
    tx = cx.tx(because="Check selector equivalence")
    for operation in (tx.migrate_claim_type, tx.retire_claim_type):
        for args in (("sample.caption",), (Record, "title"), ((Other, "label"),)):
            with pytest.raises(Sent):
                operation(*args)
            lookup.assert_called_with(tx, "sample.caption")
        with pytest.raises(TypeError, match="Record.*absent"):
            operation(Record, "absent")

    stage = Mock(side_effect=Sent)
    monkeypatch.setattr("cruxible_client.authoring.pipeline.compile_pipeline_definitions", stage)
    for field in ("sample.caption", (Record, "title"), (Ref(Other, "two"), "label")):
        with pytest.raises(Sent):
            tx.stage(Mock(), scope=[{"claim_type": field}])
        assert stage.call_args.kwargs["scope"] == ({"claim_type": "sample.caption"},)

    cx._client.get.side_effect = Sent
    with pytest.raises(Sent):
        tx.renew_mandate(
            "m",
            expires="P30D",
            subject_creation=[Record],
            scope=[{"claim_type": (Record, "title")}],
        )
    cx._client.get.side_effect = None

    link_guides = Mock(side_effect=Sent)
    monkeypatch.setattr("cruxible_client.authoring.links.link_guides", link_guides)
    with pytest.raises(Sent):
        cx.link("guide.md", guides=[(Record, "title")])
    assert link_guides.call_args.kwargs["guides"] == ("ClaimType:sample.caption",)


def test_unknown_fields_refuse_before_transport(cx: Cruxible) -> None:
    bad = (Record, "absent")
    for operation in (
        lambda: cx.query(Record, select=[bad]),
        lambda: cx.query(Record, order_by=[bad]),
        lambda: cx.query(Record, where=[{"field": bad, "eq": "a"}]),
        lambda: cx.query(Record, follow=[(bad, "alias")]),
        lambda: cx.audit(claim_type_identities=(bad,)),
        lambda: Read(bad),
        lambda: cx.set(Ref(Record, "one"), "absent", "x", because="Edit"),
        lambda: cx.add("sample.record/one", bad, "x", because="Edit"),
        lambda: cx.tx(because="Stage").stage(Mock(), scope=[{"claim_type": bad}]),
        lambda: cx.tx(because="Renew").renew_mandate("m", scope=[{"claim_type": bad}]),
    ):
        with pytest.raises(TypeError, match="Record.*absent.*available fields: title, owner"):
            operation()
    assert not cx._client.mock_calls


_VALID = """from typing import Annotated, ClassVar, Literal
from cruxible_client import Cruxible, Field, Read, Ref, Subject, Tx

class Item(Subject):
    kind: ClassVar[str] = "test.item"
    state: Annotated[Literal["open", "done"], Field(predicate="test.status")]

class Note(Subject):
    text: str

def use(cx: Cruxible, tx: Tx) -> None:
    item: Ref[Item] = tx.put(Item(id="a", state="open"), cite_by_field={"state": None})
    loaded: Item = cx.get(Item, "a")
    tx.put(Item(id="b", state="done"), based_on=[(loaded, "state")])
    tx.update(Item, "b", fields={"state": "open"}, based_on=(loaded, "state"))
    tx.migrate_claim_type(Item, "state", from_model=Item, allowed_subject_kinds=[Item])
    tx.migrate_claim_type((Item, "state"), members=["open", "done"])
    tx.migrate_claim_type("test.status", members=["open"])
    tx.retire_claim_type(Item, "state")
    tx.retire_claim_type((Item, "state"))
    tx.retire_claim_type("test.status")
    tx.repin((item, "state"), from_upstream=(item, "state"))
    tx.rebind((item, "state"), file="source#anchor")
    cx.query(
        Item,
        where=[{"field": (Item, "state"), "eq": "open"}],
        select=[(Item, "state")],
        follow=[((Item, "state"), "s"), {"field": (Item, "state"), "as": "s2"}],
        order_by=[(Item, "state")],
    )
    cx.query("test.item", select=["test.status"])
    cx.audit(claim_type_identities=((Item, "state"),), subject_kinds=(Item,))
    cx.orient(kind=Item)
    cx.duplicates(Item)
    cx.set(item, "state", item, expect=item, based_on=(item, "state"), because="Finish")
    cx.set(item, "state", [item], because="List refs")
    cx.set(item, "state", "done", based_on=[(loaded, "state")], because="From read")
    cx.add(item, (Item, "state"), "done", based_on=(loaded, "state"), because="Finish")
    cx.note("notes.md", heading="H", text="Body", about=[item], because="Note")
    cx.link("notes.md#H", about=[item], because="Link")
    cx.link("guide.md", guides=[(Item, "state")])
    cx.rebind((item, "state"), file="source#anchor", because="Rebind")
    cx.repin((item, "state"), from_upstream=(item, "state"), because="Repin")
    cx.retire((item, "state"), expect=item, because="Retire")
    Cruxible.state_input(claim_type=(Item, "state"), subject_kind=Item)
    Read((Item, "state"), subject_kind=Item, subject=item)
    Read(Item, subject=item)
"""

_INVALID = """from valid import Item, Note
from cruxible_client import Cruxible, Read, Ref, Tx

def misuse(cx: Cruxible, tx: Tx) -> None:
    cx.query(42)
    cx.audit(claim_type_identities=((Item, 42),))
    tx.migrate_claim_type(Item)
    tx.migrate_claim_type("test.status", "state")
    tx.retire_claim_type((Item, 42))
    Read((Item, "state", "extra"))
    wrong: Ref[Note] = tx.put(Item(id="a", state="done"))
    tx.put(Item(id="b", state="broken"))
    cx.set(Ref(Item, "a"), (Item, 42), "done", because="Finish")
"""


@pytest.mark.parametrize("checker", ["mypy", "pyright"])
def test_typed_model_examples(tmp_path: Path, checker: str) -> None:
    # One invocation per checker. Every negative line must fail, with no
    # diagnostics on valid usage or on the fixtures' imports and declarations.
    good, bad = tmp_path / "valid.py", tmp_path / "invalid.py"
    good.write_text(_VALID)
    bad.write_text(_INVALID)
    if checker == "mypy":
        command = [
            sys.executable,
            "-m",
            "mypy",
            "--cache-dir",
            str(tmp_path / ".mypy_cache"),
            "--no-error-summary",
            "--no-pretty",
        ]
    else:
        config = tmp_path / "pyrightconfig.json"
        config.write_text(json.dumps({"extraPaths": [str(_SRC)], "typeCheckingMode": "basic"}))
        command = (
            ["pyright"]
            if shutil.which("pyright")
            else ["uv", "run", "--no-project", "--with", "pyright==1.1.414", "pyright"]
        )
        command += ["--outputjson", "-p", str(config), "--pythonpath", sys.executable]
    result = subprocess.run(
        [*command, str(good), str(bad)], cwd=_ROOT, capture_output=True, text=True, timeout=120
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    if checker == "mypy":
        errors = {
            (Path(file).name, int(line))
            for file, line in re.findall(r"^(.+?\.py):(\d+):(?:\d+:)? error:", output, re.M)
        }
    else:
        errors = {
            (Path(d["file"]).name, d["range"]["start"]["line"] + 1)
            for d in json.loads(result.stdout)["generalDiagnostics"]
            if d["severity"] == "error"
        }
    assert errors == {
        (bad.name, line)
        for line, text in enumerate(_INVALID.splitlines(), 1)
        if text.startswith("    ")
    }, output
