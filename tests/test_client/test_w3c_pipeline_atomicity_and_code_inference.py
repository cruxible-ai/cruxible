"""W3C-1 client tests for atomic schema+pipeline resolution and safe code= inference.

Covers:
1. ``staged-enum-target-probe-2026-12-11``: narrowing an accepted enum ClaimType via
   ``tx.schema(Revised)`` and targeting it via ``tx.stage(pipe, ...)`` in ONE atomic
   transaction (both ``Emit(Revised)`` and ``Revised.emit(cx)``, both ``dry_run=True``
   and live commit + live Line execution).
2. Brand-new ``SubjectKind`` + ``ClaimType`` introduced via ``tx.schema(NewModel)``
   and immediately targeted AND read by ``tx.stage(pipe, ...)`` in the same tx.
3. Strict model-vs-effective-schema drift refusal (enum, value type, cardinality,
   keys, role/evidence policy, missing SubjectKind) instead of silent fallback.
4. Safe default ``code=`` inference from ``fn=``, ``if TYPE_CHECKING:`` allowance,
   refusals for lambda / closure / nested local / non-stdlib import / local relative
   import / post-``pipe.test()`` on-disk edit / ``code=`` + ``provider=`` mutual
   exclusion, ``enable=True`` operational separation, and retirement of legacy
   ``pipe.publish_provider(...)`` and ``provider publish --pipeline``.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Emit, Field, Pipeline, Read, Subject
from cruxible_client.advanced import PipelineError
from cruxible_client.contracts.authoring.inputs import (
    CaptureContractInput,
    CaptureContractInputRecord,
    ClaimTypeSuccessionInput,
)
from cruxible_client.contracts.claim_types import ClaimType
from cruxible_client.contracts.operational_reads import GetLineCard
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.runtime import host_api
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from tests.test_server.conftest import _fresh_playbill_http, playbill_http  # noqa: F401
from tests.test_server.test_provider_installation import installer_http  # noqa: F401
from tests.test_server.test_provider_publish import publisher  # noqa: F401


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime.now(UTC),
    )


def _load_fn_from_file(path: Path, fn_name: str, module_name: str) -> Any:
    pyc = Path(importlib.util.cache_from_source(str(path)))
    if pyc.is_file():
        pyc.unlink()
    importlib.invalidate_caches()
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return getattr(mod, fn_name)


class TicketV1(Subject):
    kind: ClassVar[str] = "demo.ticket"
    status: Annotated[
        Literal["open", "closed", "legacy"],
        Field(role="observation", permitted_roles=("observation",), evidence="self"),
    ] = "open"
    priority: Annotated[
        int,
        Field(role="observation", permitted_roles=("observation",), evidence="self"),
    ] = 1
    tag: Annotated[
        str,
        Field(role="observation", permitted_roles=("observation",), evidence="self"),
    ] = "general"


class TicketV2(Subject):
    kind: ClassVar[str] = "demo.ticket"
    status: Annotated[
        Literal["open", "closed"],
        Field(role="observation", permitted_roles=("observation",), evidence="self"),
    ] = "open"


class Advisory(Subject):
    kind: ClassVar[str] = "gate.advisory"
    status: Annotated[
        Literal["open", "mitigated"],
        Field(role="observation", permitted_roles=("observation",), evidence="self"),
    ] = "open"


class ReleaseDecision(Subject):
    kind: ClassVar[str] = "gate.release_decision"
    status: Annotated[
        Literal["ship", "block_release", "hold_for_review"],
        Field(role="normative", permitted_roles=("normative", "observation")),
    ] = "hold_for_review"


def test_staged_enum_target_probe_atomic_dry_run_commit_and_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduce staged-enum-target-probe-2026-12-11 and prove atomic dry-run, commit, and run."""
    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer = next(gen)
    try:
        _run_staged_enum_target_probe_body(test_client, instance_id, tmp_path, monkeypatch)
    finally:
        gen.close()


def _run_staged_enum_target_probe_body(
    test_client: TestClient,
    instance_id: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    host_api.attach_workspace(instance_id, str(workspace))
    manager = get_playbill_manager()
    operator = manager.provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(workspace.resolve()),)}),
    )

    cx = _make_sdk(test_client, instance_id, workspace)
    with cx.tx(because="Seed initial TicketV1 schema and feed capture contract") as seed:
        seed.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="demo.feed",
                    shape="http_response",
                    grade="observed",
                ),
            )
        )
        seed.schema(TicketV1)

    # Reducer file includes an `if TYPE_CHECKING:`-only import of a nonexistent generated module.
    reducer_file = tmp_path / "ticket_classify.py"
    reducer_file.write_text(
        "from __future__ import annotations\n"
        "import json\n"
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from gate_types import GeneratedTicketHint\n"
        "\n"
        "def classify(feed) -> list[dict[str, str]]:\n"
        '    raw = feed.decode("utf-8") if isinstance(feed, (bytes, bytearray)) else feed.text\n'
        "    payload = json.loads(raw)\n"
        "    return [\n"
        '        {"id": item["id"], "status": item["status"]}\n'
        '        for item in payload.get("tickets", [])\n'
        "    ]\n",
        encoding="utf-8",
    )
    classify_fn = _load_fn_from_file(reducer_file, "classify", "_w3c_ticket_classify")

    # Style A: client-free Pipeline with Emit(TicketV2) + Read.file(...)
    pipe_a = Pipeline(
        "demo.classify",
        inputs={
            "feed": Read.file(
                "feed.json",
                name="feed",
                capture_contract="demo.feed",
                logical_source="demo.feed",
            )
        },
        output=Emit(TicketV2, fields=("status",), role="observation"),
        fn=classify_fn,
    )
    # Run pipe.test() before staging (verifies offline EmitSpec + digest snapshot).
    rows_map, test_outcome = pipe_a.test(feed=b'{"tickets": [{"id": "t1", "status": "open"}]}')
    assert rows_map == {"ticket": [{"id": "t1", "status": "open"}]}
    assert test_outcome.status == "would_write"
    assert test_outcome.settled is False

    # Check CAS count before dry_run so we prove dry_run writes ZERO CAS blobs.
    inst_cas = manager.get(instance_id).root / "cas"
    cas_before = sorted(p.name for p in inst_cas.rglob("*") if p.is_file())

    with cx.tx(because="Preview narrowing enum and staging pipeline", dry_run=True) as preview_a:
        preview_a.schema(TicketV2)
        preview_a.stage(pipe_a, line_name="demo.classify", expires="7d", enable=True)
    assert preview_a.receipt is not None
    assert preview_a.receipt.status == "would_accept"
    assert sorted(p.name for p in inst_cas.rglob("*") if p.is_file()) == cas_before

    # Style B: bound TicketV2.emit(cx) called INSIDE tx after tx.schema(TicketV2)
    with cx.tx(because="Preview bound emit inside tx", dry_run=True) as preview_b:
        preview_b.schema(TicketV2)
        pipe_b = cx.pipeline(
            "demo.classify",
            inputs=[
                cx.file_input(
                    "feed",
                    capture_contract="demo.feed",
                    logical_source="demo.feed",
                    path="feed.json",
                )
            ],
            outputs=TicketV2.emit(cx, fields=("status",), role="observation"),
            fn=classify_fn,
        )
        preview_b.stage(pipe_b, line_name="demo.classify", expires="7d")
    assert preview_b.receipt is not None
    assert preview_b.receipt.status == "would_accept"
    assert sorted(p.name for p in inst_cas.rglob("*") if p.is_file()) == cas_before

    # Live atomic commit (narrowed enum + pipeline code + Provider + Procedure + Line + Mandate).
    with cx.tx(because="Narrow demo.ticket.status and stage classifier") as tx:
        tx.schema(TicketV2)
        tx.stage(pipe_a, line_name="demo.classify", expires="7d", enable=True)
    assert tx.receipt is not None
    assert tx.receipt.status == "accepted"

    # Verify accepted ClaimType has narrowed enum AND additive pipeline derived CaptureContract.
    from cruxible_client.contracts.claim_types import ClaimType
    from cruxible_client.contracts.shapes import Contract, EnumType

    ct_proof = cx.get("ClaimType:demo.ticket.status", detail="proof").value
    assert isinstance(ct_proof, dict)
    accepted_ct = ClaimType.model_validate(ct_proof["envelope"])
    assert isinstance(accepted_ct.value, EnumType)
    assert set(accepted_ct.value.members) == {"open", "closed"}
    assert any(
        rule.names_capture_contract(
            identity="CaptureContract:demo.classify.derived",
            shape="procedure_output",
        )
        for rule in accepted_ct.evidence_admission_policy.rules
    )

    # Verify synthesized row contract pinned the narrowed enum (NO "legacy").
    row_contract_proof = cx.get("Contract:demo.classify.ticket.row@1", detail="proof").value
    assert isinstance(row_contract_proof, dict)
    row_contract = Contract.model_validate(row_contract_proof["envelope"])
    status_ft = row_contract.fields["status"].type
    assert isinstance(status_ft, EnumType)
    assert set(status_ft.members) == {"open", "closed"}

    # Verify enable=True enabled the Line cleanly on immediate solo accept.
    line_card = cx.get("Line:demo.classify").value
    assert isinstance(line_card, GetLineCard)
    assert any(en.state == "running" for en in line_card.enablements)

    # Execute the pinned CAS Python code through the live Line!
    (workspace / "feed.json").write_text(
        json.dumps({"tickets": [{"id": "t-101", "status": "open"}]}),
        encoding="utf-8",
    )
    run_res = cx.line("demo.classify").run()
    assert run_res.succeeded, f"run failed: {run_res._raw.model_dump(mode='json')}"
    assert run_res.gate_outcome is not None
    assert run_res.gate_outcome.proposal_id is not None


def test_brand_new_subject_kind_and_claim_type_staged_with_pipeline_in_one_tx(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Brand-new SubjectKinds & ClaimTypes from tx.schema() work for Read() and Emit() in 1 tx."""
    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer = next(gen)
    try:
        cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
        gate_file = tmp_path / "gate_decide.py"
        gate_file.write_text(
            "from __future__ import annotations\n"
            "import json\n"
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from gate_types import ReleaseDecisionRow\n"
            "\n"
            "def decide(advisories: list[dict], config: bytes) -> list[dict]:\n"
            '    cfg = json.loads(config.decode("utf-8"))\n'
            '    blocked = any(row.get("status") == "open" for row in advisories)\n'
            '    out_status = "block_release" if blocked else "ship"\n'
            '    return [{"id": cfg["release"], "status": out_status}]\n',
            encoding="utf-8",
        )
        decide_fn = _load_fn_from_file(gate_file, "decide", "_w3c_gate_decide")

        gate = Pipeline(
            "gate.check",
            inputs={
                "advisories": Read(Advisory, fields=("status",)),
                "config": Read.file("gate.json"),
            },
            fn=decide_fn,
            output=Emit(ReleaseDecision, fields=("status",), role="normative"),
        )

        # Dry-run succeeds atomically before either SubjectKind exists in accepted state.
        with cx.tx(because="Preview new schema + gate pipeline", dry_run=True) as preview:
            preview.schema(Advisory, ReleaseDecision)
            preview.stage(gate, line_name="gate.check", expires="7d")
        assert preview.receipt is not None
        assert preview.receipt.status == "would_accept"

        # Live commit succeeds in ONE atomic transaction (propose-only default mandate).
        with cx.tx(because="Define advisory/decision schema and gate pipeline") as tx:
            tx.schema(Advisory, ReleaseDecision)
            tx.stage(gate, line_name="gate.check", expires="7d")
        assert tx.receipt is not None
        assert tx.receipt.status == "accepted"

        # Confirm both SubjectKinds, Procedure, Line, and Mandate landed in accepted state.
        assert cx.get("SubjectKind:gate.advisory").identity == "gate.advisory"
        assert cx.get("SubjectKind:gate.release_decision").identity == "gate.release_decision"
        assert cx.get("Procedure:gate.check").identity == "gate.check"
        assert cx.get("Line:gate.check").identity == "gate.check"
        assert cx.get("ProcedureMandate:gate.check.mandate").identity == "gate.check.mandate"
    finally:
        gen.close()


def test_model_vs_effective_schema_drift_refused_loudly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Staging a pipeline against a drifted Subject model refuses instead of silent fallback."""
    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer = next(gen)
    try:
        cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
        with cx.tx(because="Seed TicketV1") as seed:
            seed.schema(TicketV1)

        reducer_file = tmp_path / "noop_reducer.py"
        reducer_file.write_text(
            "def run(feed: bytes) -> list[dict]:\n    return []\n",
            encoding="utf-8",
        )
        run_fn = _load_fn_from_file(reducer_file, "run", "_w3c_noop_reducer")

        # 1. Enum drift without tx.schema(TicketV2)
        enum_pipe = Pipeline(
            "drift.enum",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketV2, fields=("status",), role="observation"),
            fn=run_fn,
        )
        with pytest.raises(PipelineError, match="schema drift.*demo\\.ticket\\.status"):
            with cx.tx(because="Enum drift must refuse", dry_run=True) as tx:
                tx.stage(enum_pipe, line_name="drift.enum", expires="7d")

        # 2. Value type drift (priority: str instead of int)
        class TicketTypeDrift(Subject):
            kind: ClassVar[str] = "demo.ticket"
            priority: Annotated[
                str,
                Field(role="observation", permitted_roles=("observation",), evidence="self"),
            ] = "high"

        type_pipe = Pipeline(
            "drift.type",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketTypeDrift, fields=("priority",), role="observation"),
            fn=run_fn,
        )
        with pytest.raises(PipelineError, match="schema drift.*demo\\.ticket\\.priority"):
            with cx.tx(because="Type drift must refuse", dry_run=True) as tx:
                tx.stage(type_pipe, line_name="drift.type", expires="7d")

        # 3. Cardinality drift (tag: list[str] instead of scalar str)
        class TicketCardDrift(Subject):
            kind: ClassVar[str] = "demo.ticket"
            tag: Annotated[
                list[str],
                Field(role="observation", permitted_roles=("observation",), evidence="self"),
            ] = []

        card_pipe = Pipeline(
            "drift.card",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketCardDrift, fields=("tag",), role="observation"),
            fn=run_fn,
        )
        with pytest.raises(PipelineError, match="schema drift.*cardinality"):
            with cx.tx(because="Cardinality drift must refuse", dry_run=True) as tx:
                tx.stage(card_pipe, line_name="drift.card", expires="7d")

        # 4. Key drift (different key field)
        class TicketKeyDrift(Subject):
            kind: ClassVar[str] = "demo.ticket"
            slug: Annotated[str, Field(key=True)] = "x"
            status: Annotated[
                Literal["open", "closed", "legacy"],
                Field(role="observation", permitted_roles=("observation",), evidence="self"),
            ] = "open"

        key_pipe = Pipeline(
            "drift.key",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketKeyDrift, fields=("status",), role="observation"),
            fn=run_fn,
        )
        with pytest.raises(PipelineError, match="schema drift.*key"):
            with cx.tx(because="Key drift must refuse", dry_run=True) as tx:
                tx.stage(key_pipe, line_name="drift.key", expires="7d")

        # 5. Role / policy drift (declaring normative on observation-only ClaimType)
        class TicketRoleDrift(Subject):
            kind: ClassVar[str] = "demo.ticket"
            status: Annotated[
                Literal["open", "closed", "legacy"],
                Field(role="normative", permitted_roles=("normative",), evidence="self"),
            ] = "open"

        role_pipe = Pipeline(
            "drift.role",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketRoleDrift, fields=("status",), role="normative"),
            fn=run_fn,
        )
        with pytest.raises(PipelineError, match="schema drift.*permitted_roles"):
            with cx.tx(because="Role drift must refuse", dry_run=True) as tx:
                tx.stage(role_pipe, line_name="drift.role", expires="7d")

        # 6. Missing SubjectKind (never accepted or staged)
        class UnregisteredSubject(Subject):
            kind: ClassVar[str] = "demo.unregistered"
            status: str = "ok"

        missing_pipe = Pipeline(
            "drift.missing",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(UnregisteredSubject, fields=("status",), role="observation"),
            fn=run_fn,
        )
        with pytest.raises(PipelineError, match="neither accepted nor staged"):
            with cx.tx(because="Missing kind must refuse", dry_run=True) as tx:
                tx.stage(missing_pipe, line_name="drift.missing", expires="7d")
    finally:
        gen.close()


def test_safe_code_inference_refusals_and_enable_separation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Safe default code= inference refuses unsafe callables/imports/edits; enable separated."""
    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer = next(gen)
    try:
        cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
        with cx.tx(because="Seed TicketV2") as seed:
            seed.schema(TicketV2)

        def _stage(fn: Any, *, name: str, **stage_kwargs: Any) -> Any:
            pipe = Pipeline(
                name,
                inputs={"feed": Read.file("feed.json")},
                output=Emit(TicketV2, fields=("status",), role="observation"),
                fn=fn,
            )
            with cx.tx(because=f"Stage {name}", dry_run=True) as tx:
                tx.stage(pipe, line_name=name, expires="7d", **stage_kwargs)
            return tx.receipt

        # 1. Lambda refused
        with pytest.raises(PipelineError, match="lambda"):
            _stage(lambda feed: [], name="refuse.lambda")

        # 2. Closure refused
        captured = "open"

        def closure_fn(feed: bytes) -> list[dict[str, str]]:
            return [{"id": "t1", "status": captured}]

        with pytest.raises(PipelineError, match="closure"):
            _stage(closure_fn, name="refuse.closure")

        # 3. Nested local function refused
        def nested_fn(feed: bytes) -> list[dict[str, str]]:
            return []

        with pytest.raises(PipelineError, match="nested local"):
            _stage(nested_fn, name="refuse.nested")

        # 4. Non-stdlib runtime import refused with .whl repair
        third_party_file = tmp_path / "uses_requests.py"
        third_party_file.write_text(
            "import requests\n\ndef reduce_fn(feed: bytes) -> list[dict]:\n    return []\n",
            encoding="utf-8",
        )
        # Validate via explicit code= (no need to import missing `requests` at runtime!)
        clean_file = tmp_path / "clean_reducer.py"
        clean_file.write_text(
            "import json\n\ndef reduce_fn(feed: bytes) -> list[dict]:\n    return []\n",
            encoding="utf-8",
        )
        clean_fn = _load_fn_from_file(clean_file, "reduce_fn", "_w3c_clean_reducer")
        with pytest.raises(PipelineError, match="\\.whl"):
            _stage(clean_fn, name="refuse.thirdparty", code=third_party_file)

        # 5. Local helper / relative import refused
        rel_file = tmp_path / "uses_local_helper.py"
        rel_file.write_text(
            "from .helpers import normalize\n"
            "\n"
            "def reduce_fn(feed: bytes) -> list[dict]:\n"
            "    return []\n",
            encoding="utf-8",
        )
        with pytest.raises(PipelineError, match="relative import"):
            _stage(clean_fn, name="refuse.relative", code=rel_file)

        # 6. Mutual exclusion: code= and provider= cannot both be passed
        with pytest.raises(PipelineError, match="not both"):
            _stage(clean_fn, name="refuse.both", code=clean_file, provider="some.provider")

        # 7. Post-pipe.test() on-disk edit refused until module is reloaded, rebound, and re-tested!
        editable_file = tmp_path / "editable_reducer.py"
        editable_file.write_text(
            "import json\n\n"
            "def classify(feed: bytes) -> list[dict]:\n"
            '    return [{"id": "t1", "status": "open"}]\n',
            encoding="utf-8",
        )
        editable_fn = _load_fn_from_file(editable_file, "classify", "_w3c_editable_reducer")
        pipe_edit = Pipeline(
            "demo.editcheck",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketV2, fields=("status",), role="observation"),
            fn=editable_fn,
        )
        rows_v1, outcome_v1 = pipe_edit.test(feed=b"{}")
        assert outcome_v1.status == "would_write"
        assert outcome_v1.settled is False
        assert rows_v1 is not None
        assert next(iter(rows_v1.values()))[0]["status"] == "open"
        # Modify the file on disk AFTER pipe.test() ran (without reloading editable_fn).
        editable_file.write_text(
            "import json\n\n"
            "def classify(feed: bytes) -> list[dict]:\n"
            '    return [{"id": "t1", "status": "closed"}]\n',
            encoding="utf-8",
        )
        with pytest.raises(PipelineError, match="modified on disk after pipe\\.test"):
            with cx.tx(because="Stale tested bytes must refuse", dry_run=True) as tx:
                tx.stage(pipe_edit, line_name="demo.editcheck", expires="7d")

        # Re-running pipe.test() with the OLD in-memory callable MUST refuse (cannot certify
        # edited disk bytes returning "closed" by executing the stale callable returning "open"!).
        with pytest.raises(PipelineError, match="no longer matches the file on disk"):
            pipe_edit.test(feed=b"{}")
        # Staging the stale Pipeline MUST still refuse.
        with pytest.raises(PipelineError, match="modified on disk"):
            with cx.tx(because="Unreloaded callable still refused", dry_run=True) as tx_stale:
                tx_stale.stage(pipe_edit, line_name="demo.editcheck", expires="7d")

        # Even constructing a brand-new Pipeline around the stale pre-edit callable MUST refuse
        # both pipe.test() and staging (detects post-import edits prior to binding!).
        pipe_stale_bound = Pipeline(
            "demo.editcheck",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketV2, fields=("status",), role="observation"),
            fn=editable_fn,
        )
        with pytest.raises(PipelineError, match="no longer matches the file on disk"):
            pipe_stale_bound.test(feed=b"{}")
        with pytest.raises(PipelineError, match="modified on disk|no longer matches"):
            with cx.tx(because="Pre-bind stale callable refused", dry_run=True) as tx_pre:
                tx_pre.stage(pipe_stale_bound, line_name="demo.editcheck", expires="7d")

        # Reloading the edited module, rebinding fn=, and re-running pipe.test() exercises the
        # updated code ("closed") and certifies it cleanly!
        reloaded_fn = _load_fn_from_file(editable_file, "classify", "_w3c_editable_reducer_v2")
        pipe_edit_v2 = Pipeline(
            "demo.editcheck",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketV2, fields=("status",), role="observation"),
            fn=reloaded_fn,
        )
        rows_v2, outcome_v2 = pipe_edit_v2.test(feed=b"{}")
        assert outcome_v2.status == "would_write"
        assert outcome_v2.settled is False
        assert rows_v2 is not None
        assert next(iter(rows_v2.values()))[0]["status"] == "closed"
        with cx.tx(because="Reloaded and re-tested bytes succeed", dry_run=True) as tx_ok:
            tx_ok.stage(pipe_edit_v2, line_name="demo.editcheck", expires="7d")
        assert tx_ok.receipt is not None
        assert tx_ok.receipt.status == "would_accept"

        # 8. Operational separation: enable=True does NOT enable under accept="never"
        with cx.tx(because="Propose without activating", accept="never") as tx_prop:
            tx_prop.stage(pipe_edit_v2, line_name="demo.editcheck", expires="7d", enable=True)
        assert tx_prop.receipt is not None
        assert tx_prop.receipt.status == "proposed"
        assert tx_prop.receipt.proposal_id is not None
        # Proposal is pending; Line does NOT exist in accepted state yet.
        with pytest.raises(Exception):
            cx.get("Line:demo.editcheck")
    finally:
        gen.close()


def test_nonstrict_synthesis_cache_does_not_bypass_strict_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #8: cached non-strict synthesis never satisfies a strict_drift check."""
    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer = next(gen)
    try:
        cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
        with cx.tx(because="Seed TicketV1 (enum open|closed|legacy)") as seed:
            seed.schema(TicketV1)

        reducer_file = tmp_path / "cached_drift_reducer.py"
        reducer_file.write_text(
            "def classify(existing: list[dict]) -> list[dict]:\n"
            '    return [{"id": "t1", "status": "open"}]\n',
            encoding="utf-8",
        )
        reducer_fn = _load_fn_from_file(reducer_file, "classify", "_w3c_cached_drift_reducer")

        # TicketV2 narrows status to {open, closed} — drifted against accepted TicketV1.
        pipe = cx.pipeline(
            "demo.cached_drift",
            inputs={"existing": Read(TicketV2, fields=("status",))},
            outputs=TicketV1.emit(cx, fields=("status",), role="observation"),
            fn=reducer_fn,
        )
        # Non-strict plan() populates _cached_synth with strict_drift=False.
        plan = pipe.plan()
        assert plan.procedure_name == "demo.cached_drift"
        assert pipe._cached_synth is not None  # noqa: SLF001
        assert pipe._cached_synth_strict is False  # noqa: SLF001

        # Subsequent strict staging / strict synthesis MUST NOT reuse the non-strict cache
        # and MUST refuse the drifted StatePipelineInput model!
        with pytest.raises(PipelineError, match="schema drift"):
            with cx.tx(because="Strict staging must catch drift", dry_run=True) as tx:
                tx.stage(pipe, line_name="demo.cached_drift", expires="7d")
    finally:
        gen.close()


def test_staged_claim_type_successor_excluding_target_kind_shadows_accepted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #8: a staged ClaimType successor dropping the target kind shadows accepted state."""

    class OtherRecord(Subject):
        kind: ClassVar[str] = "demo.other"
        note: Annotated[str, Field(role="observation", evidence="self")]

    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer = next(gen)
    try:
        cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
        with cx.tx(because="Seed TicketV2 and OtherRecord") as seed:
            seed.schema(TicketV2, OtherRecord)

        # Fetch the accepted demo.ticket.status ClaimType envelope so we can stage a live
        # successor narrowing allowed_subject_kinds to ("demo.other",) (excluding demo.ticket).
        got = cx.get("ClaimType:demo.ticket.status", detail="proof").value
        assert isinstance(got, dict) and isinstance(got.get("envelope"), dict)
        accepted_ct = ClaimType.model_validate(got["envelope"])
        successor_ct = accepted_ct.model_copy(update={"allowed_subject_kinds": ("demo.other",)})
        succession = ClaimTypeSuccessionInput(
            kind="claim_type_succession",
            successor=successor_ct,
        )

        reducer_file = tmp_path / "shadow_reducer.py"
        reducer_file.write_text(
            "def classify(feed: bytes) -> list[dict]:\n"
            '    return [{"id": "t1", "status": "open"}]\n',
            encoding="utf-8",
        )
        reducer_fn = _load_fn_from_file(reducer_file, "classify", "_w3c_shadow_reducer")

        # Both unqualified field name and dotted predicate name — on BOTH model and kind-string
        # targets — MUST see the shadowed removal (never resurrecting the accepted ClaimType).
        for fields_spec in (("status",), ("demo.ticket.status",)):
            pipe = Pipeline(
                "demo.shadow_check",
                inputs={"feed": Read.file("feed.json")},
                output=Emit(TicketV2, fields=fields_spec, role="observation"),
                fn=reducer_fn,
            )
            with pytest.raises(PipelineError, match="absent from accepted and staged schema"):
                with cx.tx(
                    because="Stage excluding successor + pipeline atomically",
                    dry_run=True,
                ) as tx:
                    tx.add_definitions(succession)
                    tx.stage(pipe, line_name="demo.shadow_check", expires="7d")
            # Kind-string Emit target inside the same tx also sees the shadowed removal.
            with pytest.raises(PipelineError, match="not accepted|not declared"):
                with cx.tx(
                    because="Stage excluding successor + kind-string Emit",
                    dry_run=True,
                ) as tx_kind:
                    tx_kind.add_definitions(succession)
                    cx.pipeline(
                        "demo.shadow_check_kind",
                        inputs={"feed": Read.file("feed.json")},
                        outputs=Emit("demo.ticket", fields=fields_spec, role="observation"),
                        fn=reducer_fn,
                    )
    finally:
        gen.close()


def test_legacy_publish_provider_and_cli_pipeline_flag_retired(
    publisher: tuple[TestClient, CruxibleClient, str, Any, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """W3C-2 retires Pipeline.publish_provider() and `provider publish --pipeline`."""
    from click.testing import CliRunner

    from cruxible_core.cli.main import cli
    from cruxible_core.cli.provider_publish import publish_provider_file

    test_client, sdk_transport, instance_id, _reviewer, runtime_wheel = publisher
    cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
    with cx.tx(because="Seed TicketV2 and feed contract") as seed:
        seed.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="legacy.feed",
                    shape="http_response",
                    grade="observed",
                ),
            )
        )
        seed.schema(TicketV2)

    pipe = cx.pipeline(
        "legacy.pipe",
        inputs=[
            cx.file_input(
                "feed",
                capture_contract="legacy.feed",
                logical_source="legacy.feed",
                path="feed.json",
            )
        ],
        outputs=TicketV2.emit(cx, fields=("status",), role="observation"),
        fn=lambda feed: [],
    )
    assert not hasattr(Pipeline, "publish_provider")
    assert not hasattr(pipe, "publish_provider")

    reducer = tmp_path / "legacy_reduce.py"
    reducer.write_text(
        'def reduce_feed(feed):\n    return [{"id": "t1", "status": "open"}]\n',
        encoding="utf-8",
    )

    # CLI rejects retired --pipeline / --capability / --fn flags on `provider publish`.
    runner = CliRunner()
    for bad_flag in (
        ["--pipeline", "legacy.pipe"],
        ["--capability", "x@1"],
        ["--fn", "reduce_feed"],
    ):
        res = runner.invoke(cli, ["provider", "publish", str(reducer), *bad_flag])
        assert res.exit_code != 0
        assert "no such option" in res.output.lower()

    # Replacement single-proposal workflow stages Procedure + CAS code + Line atomically.
    with cx.tx(because="Stage replacement single-proposal pipeline") as tx1:
        tx1.stage(
            pipe,
            code=reducer,
            fn_name="reduce_feed",
            line_name="legacy.pipe",
            mandate="settle",
            allow_create=True,
            expires="P30D",
        )
    assert tx1.receipt is not None
    assert tx1.receipt.status == "accepted"

    # Standalone @derive provider publish remains strictly preserved.
    standalone = tmp_path / "standalone_derive.py"
    standalone.write_text(
        "from cruxible_provider_runtime import derive\n\n"
        "@derive(\n"
        "    'legacy.standalone_echo',\n"
        "    serves='legacy.standalone_echo',\n"
        "    input_contract='legacy.standalone_in@1',\n"
        "    output_contract='legacy.standalone_out@1',\n"
        ")\n"
        "def echo(value: str) -> dict[str, str]:\n"
        '    """Echo one string value."""\n'
        "    return {'echoed': value}\n",
        encoding="utf-8",
    )
    declares = tmp_path / "declares.json"
    declares.write_text(
        json.dumps(
            {
                "contracts": [
                    {
                        "name": "legacy.standalone_in",
                        "version": 1,
                        "fields": {"value": {"type": {"kind": "string"}}},
                    },
                    {
                        "name": "legacy.standalone_out",
                        "version": 1,
                        "fields": {"echoed": {"type": {"kind": "string"}}},
                    },
                ],
                "capture_kinds": [],
            }
        ),
        encoding="utf-8",
    )
    installed = publish_provider_file(
        sdk_transport,
        instance_id,
        standalone,
        declares=declares,
        runtime_wheel=runtime_wheel,
    )
    assert installed.install.build


def test_helper_default_and_closure_edits_before_pipeline_construction_refuse_certification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 High #2: editing helper defaults or closure factory args refuses certification."""
    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer_key = next(gen)
    try:
        cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
        with cx.tx(because="Seed schema for helper default certification check") as seed:
            seed.add_definitions(
                CaptureContractInput(
                    kind="capture_contract",
                    capture_contract=CaptureContractInputRecord(
                        name="demo.feed",
                        shape="http_response",
                        grade="observed",
                    ),
                )
            )
            seed.schema(TicketV2)

        # 1. Exact Astra repro: positional helper default edited from "open" -> "closed"
        #    BEFORE Pipeline(...) construction!
        helper_file = tmp_path / "helper_default_reducer.py"
        helper_file.write_text(
            "def helper(status: str = 'open') -> str:\n"
            "    return status\n\n"
            "def classify(feed: bytes) -> list[dict]:\n"
            "    return [{'id': 't1', 'status': helper()}]\n",
            encoding="utf-8",
        )
        stale_fn = _load_fn_from_file(helper_file, "classify", "_w3c_helper_default_v1")
        # Edit helper default on disk BEFORE Pipeline construction (stale_fn still returns "open").
        helper_file.write_text(
            "def helper(status: str = 'closed') -> str:\n"
            "    return status\n\n"
            "def classify(feed: bytes) -> list[dict]:\n"
            "    return [{'id': 't1', 'status': helper()}]\n",
            encoding="utf-8",
        )
        pipe_stale = Pipeline(
            "demo.helper_default",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketV2, fields=("status",), role="observation"),
            fn=stale_fn,
        )
        with pytest.raises(PipelineError, match="default argument value of helper function"):
            pipe_stale.test(feed=b"{}")
        with pytest.raises(PipelineError, match="modified on disk|default argument value"):
            with cx.tx(because="Must refuse stale helper default", dry_run=True) as tx_bad:
                tx_bad.stage(pipe_stale, line_name="demo.helper_default", expires="7d")

        # Reload + rebind + re-test exercises "closed" and certifies + stages cleanly!
        reloaded_fn = _load_fn_from_file(helper_file, "classify", "_w3c_helper_default_v2")
        pipe_fresh = Pipeline(
            "demo.helper_default",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketV2, fields=("status",), role="observation"),
            fn=reloaded_fn,
        )
        rows, outcome = pipe_fresh.test(feed=b"{}")
        assert outcome.status == "would_write"
        assert outcome.settled is False
        assert rows is not None and next(iter(rows.values()))[0]["status"] == "closed"
        with cx.tx(because="Reloaded helper default certifies cleanly", dry_run=True) as tx_ok:
            tx_ok.stage(pipe_fresh, line_name="demo.helper_default", expires="7d")
        assert tx_ok.receipt is not None and tx_ok.receipt.status == "would_accept"

        # 2. Keyword-only helper default & transitive helper-chain constant edited before bind.
        kw_file = tmp_path / "helper_kw_default_reducer.py"
        kw_file.write_text(
            "DEFAULT_STATUS = 'open'\n\n"
            "def leaf(*, status: str = DEFAULT_STATUS) -> str:\n"
            "    return status\n\n"
            "def mid() -> str:\n"
            "    return leaf()\n\n"
            "def classify(feed: bytes) -> list[dict]:\n"
            "    return [{'id': 't1', 'status': mid()}]\n",
            encoding="utf-8",
        )
        stale_kw_fn = _load_fn_from_file(kw_file, "classify", "_w3c_helper_kw_v1")
        kw_file.write_text(
            "DEFAULT_STATUS = 'closed'\n\n"
            "def leaf(*, status: str = DEFAULT_STATUS) -> str:\n"
            "    return status\n\n"
            "def mid() -> str:\n"
            "    return leaf()\n\n"
            "def classify(feed: bytes) -> list[dict]:\n"
            "    return [{'id': 't1', 'status': mid()}]\n",
            encoding="utf-8",
        )
        pipe_kw_stale = Pipeline(
            "demo.helper_kw_default",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketV2, fields=("status",), role="observation"),
            fn=stale_kw_fn,
        )
        with pytest.raises(PipelineError, match="keyword-only default|module constant"):
            pipe_kw_stale.test(feed=b"{}")

        # 3. Closure factory helper edited from _make('open') -> _make('closed') before bind.
        closure_file = tmp_path / "helper_closure_reducer.py"
        closure_file.write_text(
            "def _make(status: str):\n"
            "    def _get() -> str:\n"
            "        return status\n"
            "    return _get\n\n"
            "pick_status = _make('open')\n\n"
            "def classify(feed: bytes) -> list[dict]:\n"
            "    return [{'id': 't1', 'status': pick_status()}]\n",
            encoding="utf-8",
        )
        stale_closure_fn = _load_fn_from_file(closure_file, "classify", "_w3c_helper_closure_v1")
        closure_file.write_text(
            "def _make(status: str):\n"
            "    def _get() -> str:\n"
            "        return status\n"
            "    return _get\n\n"
            "pick_status = _make('closed')\n\n"
            "def classify(feed: bytes) -> list[dict]:\n"
            "    return [{'id': 't1', 'status': pick_status()}]\n",
            encoding="utf-8",
        )
        pipe_closure_stale = Pipeline(
            "demo.helper_closure",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketV2, fields=("status",), role="observation"),
            fn=stale_closure_fn,
        )
        with pytest.raises(PipelineError, match="closure cell"):
            pipe_closure_stale.test(feed=b"{}")
        reloaded_closure_fn = _load_fn_from_file(closure_file, "classify", "_w3c_helper_closure_v2")
        pipe_closure_ok = Pipeline(
            "demo.helper_closure",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketV2, fields=("status",), role="observation"),
            fn=reloaded_closure_fn,
        )
        rows_c, outcome_c = pipe_closure_ok.test(feed=b"{}")
        assert outcome_c.status == "would_write"
        assert outcome_c.settled is False
        assert rows_c is not None and next(iter(rows_c.values()))[0]["status"] == "closed"
    finally:
        gen.close()


def test_staticmethod_and_non_literal_assign_edits_on_steps_refuse_certification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #5: stale @staticmethod and LIMIT=int('2')->int('3') on steps= refuse."""
    from cruxible_client import Derive

    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer_key = next(gen)
    try:
        cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
        with cx.tx(
            because="Seed schema for staticmethod and non-literal certification checks"
        ) as s:
            s.add_definitions(
                CaptureContractInput(
                    kind="capture_contract",
                    capture_contract=CaptureContractInputRecord(
                        name="demo.feed",
                        shape="http_response",
                        grade="observed",
                    ),
                )
            )
            s.schema(TicketV2)

        # 1. Pre-construction edited @staticmethod helper on a class referenced by step 2.
        static_file = tmp_path / "static_helper_steps.py"
        static_file.write_text(
            "class Rules:\n"
            "    @staticmethod\n"
            "    def status_for(n: int) -> str:\n"
            "        return 'open' if n < 2 else 'closed'\n\n"
            "def parse(feed):\n"
            "    return {'n': int(feed.json()['n'])}\n\n"
            "def decide(parsed):\n"
            "    return [{'id': 't1', 'status': Rules.status_for(parsed['n'])}]\n",
            encoding="utf-8",
        )
        stale_parse = _load_fn_from_file(static_file, "parse", "_w3c_static_steps_v1")
        stale_decide = getattr(sys.modules["_w3c_static_steps_v1"], "decide")

        # Edit @staticmethod BEFORE Pipeline(...) construction (memory 'open', disk 'closed').
        static_file.write_text(
            "class Rules:\n"
            "    @staticmethod\n"
            "    def status_for(n: int) -> str:\n"
            "        return 'closed' if n < 2 else 'open'\n\n"
            "def parse(feed):\n"
            "    return {'n': int(feed.json()['n'])}\n\n"
            "def decide(parsed):\n"
            "    return [{'id': 't1', 'status': Rules.status_for(parsed['n'])}]\n",
            encoding="utf-8",
        )
        pipe_static_stale = Pipeline(
            "demo.static_steps",
            inputs={"feed": Read.file("feed.json")},
            steps={
                "parsed": Derive(stale_parse, inputs=["feed"]),
                "decision": Derive(stale_decide, inputs=["parsed"]),
            },
            output=Emit(TicketV2, fields=("status",), role="observation"),
        )
        with pytest.raises(PipelineError, match="class helper Rules.status_for"):
            pipe_static_stale.test(feed=b'{"n": 1}')
        with pytest.raises(PipelineError, match="class helper Rules.status_for|modified on disk"):
            with cx.tx(because="Must refuse stale staticmethod", dry_run=True) as tx_bad:
                tx_bad.stage(pipe_static_stale, line_name="demo.static_steps", expires="7d")

        # Reload + rebind + re-test certifies cleanly!
        fresh_parse = _load_fn_from_file(static_file, "parse", "_w3c_static_steps_v2")
        fresh_decide = getattr(sys.modules["_w3c_static_steps_v2"], "decide")
        pipe_static_ok = Pipeline(
            "demo.static_steps",
            inputs={"feed": Read.file("feed.json")},
            steps={
                "parsed": Derive(fresh_parse, inputs=["feed"]),
                "decision": Derive(fresh_decide, inputs=["parsed"]),
            },
            output=Emit(TicketV2, fields=("status",), role="observation"),
        )
        res_ok = pipe_static_ok.test(feed=b'{"n": 1}')
        assert res_ok.status == "would_write" and res_ok.settled is False
        assert res_ok.writes["ticket"] == [{"id": "t1", "status": "closed"}]
        with cx.tx(because="Reloaded staticmethod certifies cleanly", dry_run=True) as tx_ok:
            tx_ok.stage(pipe_static_ok, line_name="demo.static_steps", expires="7d")
        assert tx_ok.receipt is not None and tx_ok.receipt.status == "would_accept"

        # 2. Pre-construction edited non-literal LIMIT = int("2") -> int("3") on step 2 of steps=.
        limit_file = tmp_path / "non_literal_limit_steps.py"
        limit_file.write_text(
            'LIMIT = int("2")\n\n'
            "def parse(feed):\n"
            "    return {'n': int(feed.json()['n'])}\n\n"
            "def decide(parsed):\n"
            "    status = 'open' if parsed['n'] < LIMIT else 'closed'\n"
            "    return [{'id': 't1', 'status': status}]\n",
            encoding="utf-8",
        )
        stale_l_parse = _load_fn_from_file(limit_file, "parse", "_w3c_limit_steps_v1")
        stale_l_decide = getattr(sys.modules["_w3c_limit_steps_v1"], "decide")

        # Edit LIMIT = int("2") -> int("3") on disk BEFORE Pipeline(...) construction!
        limit_file.write_text(
            'LIMIT = int("3")\n\n'
            "def parse(feed):\n"
            "    return {'n': int(feed.json()['n'])}\n\n"
            "def decide(parsed):\n"
            "    status = 'open' if parsed['n'] < LIMIT else 'closed'\n"
            "    return [{'id': 't1', 'status': status}]\n",
            encoding="utf-8",
        )
        pipe_limit_stale = Pipeline(
            "demo.limit_steps",
            inputs={"feed": Read.file("feed.json")},
            steps={
                "parsed": Derive(stale_l_parse, inputs=["feed"]),
                "decision": Derive(stale_l_decide, inputs=["parsed"]),
            },
            output=Emit(TicketV2, fields=("status",), role="observation"),
        )
        with pytest.raises(PipelineError, match="module constant 'LIMIT'"):
            pipe_limit_stale.test(feed=b'{"n": 2}')
        with pytest.raises(PipelineError, match="module constant 'LIMIT'|modified on disk"):
            with cx.tx(because="Must refuse stale LIMIT", dry_run=True) as tx_bad2:
                tx_bad2.stage(pipe_limit_stale, line_name="demo.limit_steps", expires="7d")

        # Reload + rebind + re-test certifies cleanly (n=2 < 3 -> 'open')!
        fresh_l_parse = _load_fn_from_file(limit_file, "parse", "_w3c_limit_steps_v2")
        fresh_l_decide = getattr(sys.modules["_w3c_limit_steps_v2"], "decide")
        pipe_limit_ok = Pipeline(
            "demo.limit_steps",
            inputs={"feed": Read.file("feed.json")},
            steps={
                "parsed": Derive(fresh_l_parse, inputs=["feed"]),
                "decision": Derive(fresh_l_decide, inputs=["parsed"]),
            },
            output=Emit(TicketV2, fields=("status",), role="observation"),
        )
        res_l_ok = pipe_limit_ok.test(feed=b'{"n": 2}')
        assert res_l_ok.status == "would_write" and res_l_ok.settled is False
        assert res_l_ok.writes["ticket"] == [{"id": "t1", "status": "open"}]
        with cx.tx(because="Reloaded non-literal LIMIT certifies cleanly", dry_run=True) as tx_ok2:
            tx_ok2.stage(pipe_limit_ok, line_name="demo.limit_steps", expires="7d")
        assert tx_ok2.receipt is not None and tx_ok2.receipt.status == "would_accept"
    finally:
        for m in (
            "_w3c_static_steps_v1",
            "_w3c_static_steps_v2",
            "_w3c_limit_steps_v1",
            "_w3c_limit_steps_v2",
        ):
            sys.modules.pop(m, None)
        gen.close()


def test_mro_base_swap_class_attr_override_add_remove_and_unevaluable_defaults_refuse_certification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 High #3: Certifier verifies declared MRO bases (order), added/removed overriding
    class attributes, and fails closed on unevaluable defaults.
    """
    from cruxible_client import Derive, Emit, Pipeline, Read
    from cruxible_client.authoring.pipeline import PipelineError

    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer_key = next(gen)
    loaded_mods: list[str] = []
    try:
        cx = _make_sdk(test_client, instance_id, tmp_path / "ws")
        with cx.tx(because="Seed TicketV2 schema for R2 High #3.") as tx:
            tx.schema(TicketV2)
        cx.refresh()

        # (a) MRO base swap: class Rule(A, B) -> class Rule(B, A)
        mro_file = tmp_path / "mro_swap.py"
        mro_file.write_text(
            "class A:\n"
            "    STATUS = 'open'\n\n"
            "class B:\n"
            "    STATUS = 'closed'\n\n"
            "class Rule(A, B):\n"
            "    pass\n\n"
            "def reduce_mro(feed):\n"
            "    return [{'id': feed.json()['id'], 'status': Rule.STATUS}]\n",
            encoding="utf-8",
        )
        loaded_mods.append("_w3c_r2_mro_v1")
        stale_mro_fn = _load_fn_from_file(mro_file, "reduce_mro", "_w3c_r2_mro_v1")

        # Swap bases (A, B) -> (B, A) BEFORE Pipeline(...) construction!
        mro_file.write_text(
            "class A:\n"
            "    STATUS = 'open'\n\n"
            "class B:\n"
            "    STATUS = 'closed'\n\n"
            "class Rule(B, A):\n"
            "    pass\n\n"
            "def reduce_mro(feed):\n"
            "    return [{'id': feed.json()['id'], 'status': Rule.STATUS}]\n",
            encoding="utf-8",
        )
        pipe_mro_stale = Pipeline(
            "demo.r2_mro_swap",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketV2, fields=("status",), role="observation"),
            fn=stale_mro_fn,
        )
        with pytest.raises(PipelineError, match="MRO order|base class"):
            pipe_mro_stale.test(feed=b'{"id": "t1"}')
        with pytest.raises(PipelineError, match="MRO order|base class|modified on disk"):
            with cx.tx(because="Must refuse stale MRO order", dry_run=True) as tx_mro_bad:
                tx_mro_bad.stage(pipe_mro_stale, line_name="demo.r2_mro_swap", expires="7d")

        # Reload + rebind + re-test certifies cleanly!
        loaded_mods.append("_w3c_r2_mro_v2")
        fresh_mro_fn = _load_fn_from_file(mro_file, "reduce_mro", "_w3c_r2_mro_v2")
        pipe_mro_ok = Pipeline(
            "demo.r2_mro_swap",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketV2, fields=("status",), role="observation"),
            fn=fresh_mro_fn,
        )
        res_mro = pipe_mro_ok.test(feed=b'{"id": "t1"}')
        assert res_mro.writes["ticket"] == [{"id": "t1", "status": "closed"}]
        with cx.tx(because="Reloaded MRO certifies cleanly", dry_run=True) as tx_mro_ok:
            tx_mro_ok.stage(pipe_mro_ok, line_name="demo.r2_mro_swap", expires="7d")
        assert tx_mro_ok.receipt is not None and tx_mro_ok.receipt.status == "would_accept"

        # (b1) Adding an overriding class attribute on disk (Child inherits -> overrides STATUS)
        attr_add_file = tmp_path / "attr_add.py"
        attr_add_file.write_text(
            "class Base:\n"
            "    STATUS = 'open'\n\n"
            "class Child(Base):\n"
            "    pass\n\n"
            "def reduce_attr(feed):\n"
            "    return [{'id': feed.json()['id'], 'status': Child.STATUS}]\n",
            encoding="utf-8",
        )
        loaded_mods.append("_w3c_r2_attr_v1")
        stale_add_fn = _load_fn_from_file(attr_add_file, "reduce_attr", "_w3c_r2_attr_v1")

        # Add overriding Child.STATUS = 'closed' on disk BEFORE Pipeline(...) construction!
        attr_add_file.write_text(
            "class Base:\n"
            "    STATUS = 'open'\n\n"
            "class Child(Base):\n"
            "    STATUS = 'closed'\n\n"
            "def reduce_attr(feed):\n"
            "    return [{'id': feed.json()['id'], 'status': Child.STATUS}]\n",
            encoding="utf-8",
        )
        pipe_add_stale = Pipeline(
            "demo.r2_attr_override",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketV2, fields=("status",), role="observation"),
            fn=stale_add_fn,
        )
        with pytest.raises(PipelineError, match="class attribute Child.STATUS was added"):
            pipe_add_stale.test(feed=b'{"id": "t1"}')
        with pytest.raises(PipelineError, match="class attribute Child.STATUS|modified on disk"):
            with cx.tx(because="Must refuse newly added override attr", dry_run=True) as tx_add_bad:
                tx_add_bad.stage(pipe_add_stale, line_name="demo.r2_attr_override", expires="7d")

        # Reload + rebind + re-test certifies with Child.STATUS == 'closed'!
        loaded_mods.append("_w3c_r2_attr_v2")
        fresh_add_fn = _load_fn_from_file(attr_add_file, "reduce_attr", "_w3c_r2_attr_v2")
        pipe_add_ok = Pipeline(
            "demo.r2_attr_override",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketV2, fields=("status",), role="observation"),
            fn=fresh_add_fn,
        )
        res_add = pipe_add_ok.test(feed=b'{"id": "t1"}')
        assert res_add.writes["ticket"] == [{"id": "t1", "status": "closed"}]
        with cx.tx(because="Reloaded added override certifies", dry_run=True) as tx_add_ok:
            tx_add_ok.stage(pipe_add_ok, line_name="demo.r2_attr_override", expires="7d")
        assert tx_add_ok.receipt is not None and tx_add_ok.receipt.status == "would_accept"

        # (b2) Removing overriding Child.STATUS on disk (falls back to Base.STATUS = 'open')!
        attr_add_file.write_text(
            "class Base:\n"
            "    STATUS = 'open'\n\n"
            "class Child(Base):\n"
            "    pass\n\n"
            "def reduce_attr(feed):\n"
            "    return [{'id': feed.json()['id'], 'status': Child.STATUS}]\n",
            encoding="utf-8",
        )
        pipe_rem_stale = Pipeline(
            "demo.r2_attr_override",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketV2, fields=("status",), role="observation"),
            fn=fresh_add_fn,
        )
        with pytest.raises(PipelineError, match="class attribute Child.STATUS was removed"):
            pipe_rem_stale.test(feed=b'{"id": "t1"}')
        with pytest.raises(PipelineError, match="class attribute Child.STATUS|modified on disk"):
            with cx.tx(because="Must refuse removed override attr", dry_run=True) as tx_rem_bad:
                tx_rem_bad.stage(pipe_rem_stale, line_name="demo.r2_attr_override", expires="7d")

        # Reload + rebind + re-test certifies with Base.STATUS == 'open'!
        loaded_mods.append("_w3c_r2_attr_v3")
        fresh_rem_fn = _load_fn_from_file(attr_add_file, "reduce_attr", "_w3c_r2_attr_v3")
        pipe_rem_ok = Pipeline(
            "demo.r2_attr_override",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketV2, fields=("status",), role="observation"),
            fn=fresh_rem_fn,
        )
        res_rem = pipe_rem_ok.test(feed=b'{"id": "t1"}')
        assert res_rem.writes["ticket"] == [{"id": "t1", "status": "open"}]
        with cx.tx(because="Reloaded removed override certifies", dry_run=True) as tx_rem_ok:
            tx_rem_ok.stage(pipe_rem_ok, line_name="demo.r2_attr_override", expires="7d")
        assert tx_rem_ok.receipt is not None and tx_rem_ok.receipt.status == "would_accept"

        # (c) Unevaluable default: int("2".strip()) -> int("3".strip()) MUST fail closed!
        dflt_file = tmp_path / "uneval_default.py"
        dflt_file.write_text(
            "def parse(feed):\n"
            "    return {'n': int(feed.json()['n'])}\n\n"
            'def decide(parsed, limit=int("2".strip())):\n'
            "    status = 'open' if parsed['n'] < limit else 'closed'\n"
            "    return [{'id': 't1', 'status': status}]\n",
            encoding="utf-8",
        )
        loaded_mods.append("_w3c_r2_dflt_v1")
        stale_d_parse = _load_fn_from_file(dflt_file, "parse", "_w3c_r2_dflt_v1")
        stale_d_decide = getattr(sys.modules["_w3c_r2_dflt_v1"], "decide")

        # Edit unevaluable default BEFORE Pipeline(...) construction!
        dflt_file.write_text(
            "def parse(feed):\n"
            "    return {'n': int(feed.json()['n'])}\n\n"
            'def decide(parsed, limit=int("3".strip())):\n'
            "    status = 'open' if parsed['n'] < limit else 'closed'\n"
            "    return [{'id': 't1', 'status': status}]\n",
            encoding="utf-8",
        )
        pipe_dflt_stale = Pipeline(
            "demo.r2_uneval_dflt",
            inputs={"feed": Read.file("feed.json")},
            steps={
                "parsed": Derive(stale_d_parse, inputs=["feed"]),
                "decision": Derive(stale_d_decide, inputs=["parsed"]),
            },
            output=Emit(TicketV2, fields=("status",), role="observation"),
        )
        with pytest.raises(PipelineError, match="non-static expression"):
            pipe_dflt_stale.test(feed=b'{"n": 2}')
        with pytest.raises(PipelineError, match="non-static expression|modified on disk"):
            with cx.tx(because="Must refuse unevaluable default", dry_run=True) as tx_dflt_bad:
                tx_dflt_bad.stage(pipe_dflt_stale, line_name="demo.r2_uneval_dflt", expires="7d")

        # Switching to static default + reload + rebind + re-test certifies cleanly!
        dflt_file.write_text(
            "def parse(feed):\n"
            "    return {'n': int(feed.json()['n'])}\n\n"
            'def decide(parsed, limit=int("3")):\n'
            "    status = 'open' if parsed['n'] < limit else 'closed'\n"
            "    return [{'id': 't1', 'status': status}]\n",
            encoding="utf-8",
        )
        loaded_mods.append("_w3c_r2_dflt_v2")
        fresh_d_parse = _load_fn_from_file(dflt_file, "parse", "_w3c_r2_dflt_v2")
        fresh_d_decide = getattr(sys.modules["_w3c_r2_dflt_v2"], "decide")
        pipe_dflt_ok = Pipeline(
            "demo.r2_uneval_dflt",
            inputs={"feed": Read.file("feed.json")},
            steps={
                "parsed": Derive(fresh_d_parse, inputs=["feed"]),
                "decision": Derive(fresh_d_decide, inputs=["parsed"]),
            },
            output=Emit(TicketV2, fields=("status",), role="observation"),
        )
        res_dflt = pipe_dflt_ok.test(feed=b'{"n": 2}')
        assert res_dflt.writes["ticket"] == [{"id": "t1", "status": "open"}]
        with cx.tx(because="Reloaded static default certifies", dry_run=True) as tx_dflt_ok:
            tx_dflt_ok.stage(pipe_dflt_ok, line_name="demo.r2_uneval_dflt", expires="7d")
        assert tx_dflt_ok.receipt is not None and tx_dflt_ok.receipt.status == "would_accept"
    finally:
        for m in loaded_mods:
            sys.modules.pop(m, None)
        gen.close()


def test_s2_bug5_pipeline_revision_adds_read_new_model_with_tx_schema_in_same_tx(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 BUG-5 (7b-ii): Revising an existing pipeline to add ``Read(NewModel)`` alongside
    ``tx.schema(NewModel)`` in the same transaction succeeds because ``_extract_new_slot_caps``
    reuses the compiled spec / ``pending_definitions`` instead of re-synthesizing blindly.
    """
    from cruxible_client import Emit, Pipeline, Read, Subject

    class Bug5Rule(Subject):
        kind: ClassVar[str] = "demo.bug5_rule"
        code: Annotated[str, Field(key=True, description="Rule code")]
        limit: Annotated[int, Field(role="normative", description="Threshold")]

    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer_key = next(gen)
    workspace = tmp_path / "ws_bug5"
    workspace.mkdir(parents=True, exist_ok=True)
    cx = _make_sdk(test_client, instance_id, workspace)
    loaded_mods: list[str] = []
    try:
        with cx.tx(because="Seed TicketV2 for BUG-5") as tx_init:
            tx_init.schema(TicketV2)
        assert tx_init.receipt is not None and tx_init.receipt.status == "accepted"
        cx.refresh()

        (workspace / "feed.json").write_text('{"id": "t-1", "score": 5}', encoding="utf-8")

        v1_file = tmp_path / "bug5_v1.py"
        v1_file.write_text(
            "def reduce_v1(feed):\n"
            "    d = feed.json()\n"
            "    return [{'id': d['id'], 'status': 'open'}]\n",
            encoding="utf-8",
        )
        loaded_mods.append("_w3c_bug5_v1")
        fn_v1 = _load_fn_from_file(v1_file, "reduce_v1", "_w3c_bug5_v1")
        pipe_v1 = Pipeline(
            "demo.bug5_rev",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketV2, fields=("status",), role="observation"),
            fn=fn_v1,
        )
        with cx.tx(because="Stage initial v1 pipeline") as tx_v1:
            tx_v1.stage(pipe_v1, line_name="demo.bug5_rev", expires="7d")
        assert tx_v1.receipt is not None and tx_v1.receipt.status == "accepted"
        cx.refresh()

        # Revise the existing pipeline to add Read(Bug5Rule) AND declare Bug5Rule in the SAME tx!
        v2_file = tmp_path / "bug5_v2.py"
        v2_file.write_text(
            "def reduce_v2(feed, rules):\n"
            "    d = feed.json()\n"
            "    hit = any(int(r['limit']) <= int(d['score']) for r in rules)\n"
            "    return [{'id': d['id'], 'status': 'closed' if hit else 'open'}]\n",
            encoding="utf-8",
        )
        loaded_mods.append("_w3c_bug5_v2")
        fn_v2 = _load_fn_from_file(v2_file, "reduce_v2", "_w3c_bug5_v2")
        pipe_v2 = Pipeline(
            "demo.bug5_rev",
            inputs={"feed": Read.file("feed.json"), "rules": Read(Bug5Rule)},
            output=Emit(TicketV2, fields=("status",), role="observation"),
            fn=fn_v2,
        )
        with cx.tx(
            because="Revise pipeline adding Read(Bug5Rule) with tx.schema(Bug5Rule)"
        ) as tx_v2:
            tx_v2.schema(Bug5Rule)
            tx_v2.stage(pipe_v2, line_name="demo.bug5_rev", expect_existing=True, expires="7d")
        assert tx_v2.receipt is not None and tx_v2.receipt.status == "accepted"
    finally:
        for m in loaded_mods:
            sys.modules.pop(m, None)
        gen.close()
