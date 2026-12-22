"""W3C-2 Deliverable C tests: optional generated pipeline row types and AST drift checks.

Covers:
1. Generated reducer row types remain strictly optional (``not_referenced`` permits staging).
2. Explicit ``pipe.write_types(cx)`` writes deterministic ``# cruxible-pipeline-types-v1``
   TypedDicts; plain ``pipe.plan(cx)`` and ``tx.stage(pipe)`` NEVER modify author files.
3. Current referenced generated types pass ``plan`` and ``tx.stage`` cleanly.
4. Unrelated schema changes (both accepted and staged in the same ``tx``) NEVER trigger drift.
5. Changed enum member (both accepted and same-``tx`` staged) is diagnosed in ``plan.type_drift``
   (reporting the exact added/removed enum member) and refused BEFORE proposal submission on
   ``tx.stage(pipe)`` with zero CAS/proposal writes and repair naming ``pipe.write_types(cx)``
   and ``cruxible pipeline plan <target> --write-types``.
6. Referenced-but-missing generated types are diagnosed in ``plan`` and refused pre-submission.
7. Unused (even stale) generated types files/imports are permitted cleanly.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from cruxible_client import (
    Cruxible,
    CruxibleClient,
    Emit,
    Field,
    Pipeline,
    PipelineTypeDriftReport,
    PipelineTypesResult,
    Read,
    Subject,
)
from cruxible_client.authoring.pipeline import PipelineError
from tests.test_server.conftest import playbill_http  # noqa: F401


class TicketV1(Subject):
    kind: ClassVar[str] = "w3c2c.ticket"
    slug: Annotated[str, Field(key=True, description="Ticket slug")]
    status: Annotated[
        Literal["open", "triaged", "closed"],
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Ticket workflow status",
        ),
    ]


class TicketV2(Subject):
    kind: ClassVar[str] = "w3c2c.ticket"
    slug: Annotated[str, Field(key=True, description="Ticket slug")]
    status: Annotated[
        Literal["open", "triaged", "escalated", "closed"],
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Ticket workflow status (adds escalated)",
        ),
    ]


class ServiceV1(Subject):
    kind: ClassVar[str] = "w3c2c.service"
    slug: Annotated[str, Field(key=True, description="Service slug")]
    tier: Annotated[
        Literal["gold", "silver"],
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Service tier",
        ),
    ]


class UnrelatedNote(Subject):
    kind: ClassVar[str] = "w3c2c.unrelated_note"
    summary: Annotated[
        str,
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Unrelated note",
        ),
    ]


class UnrelatedBadge(Subject):
    kind: ClassVar[str] = "w3c2c.unrelated_badge"
    level: Annotated[
        Literal["bronze", "platinum"],
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Unrelated badge level",
        ),
    ]


class FeedPayloadModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    batch_id: str
    severity: Literal["low", "high"]


def _connect(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
    )


def _load_module(path: Path, mod_name: str) -> Any:
    sys.modules.pop(mod_name, None)
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_generated_types_optionality_write_types_enum_drift_and_unrelated_isolation(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, instance_id, _ = playbill_http
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)

    with cx.tx(because="Seed initial schemas") as tx:
        tx.schema(TicketV1, ServiceV1)
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    cx.refresh()

    # 1. Plain pipeline without any generated types: strictly optional, plain plan/stage never
    #    write any files on disk.
    mod_plain = "w3c2c_plain_reducer_mod"
    mod_typed = "w3c2c_typed_reducer_mod"
    try:
        plain_file = tmp_path / "plain_gate.py"
        plain_file.write_text(
            "def reduce(feed, services):\n"
            "    data = feed.json()\n"
            "    return [{'slug': data['batch_id'], 'status': 'open'}]\n",
            encoding="utf-8",
        )
        m_plain = _load_module(plain_file, mod_plain)
        plain_pipe = Pipeline(
            "w3c2c.plain_gate",
            inputs={
                "feed": Read.file("feed.json", model=FeedPayloadModel),
                "services": Read(ServiceV1),
            },
            output=Emit("w3c2c.ticket"),
            fn=m_plain.reduce,
        )
        plain_types_path = tmp_path / "plain_gate_types.py"
        plan0 = plain_pipe.plan(cx)
        assert plan0.type_drift is not None
        assert plan0.type_drift.status == "not_referenced"
        assert plan0.type_drift.drifted is False
        assert not plain_types_path.exists()

        # 2. Explicit pipe.write_types(cx) generates sibling *_types.py with exact TypedDicts.
        typed_file = tmp_path / "typed_gate.py"
        typed_file.write_text(
            "from __future__ import annotations\n"
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from typed_gate_types import FeedFilePayload, ServicesInputRow, TicketRow\n\n"
            "def reduce(feed, services: list[ServicesInputRow]) -> list[TicketRow]:\n"
            "    data: FeedFilePayload = feed.json()\n"
            "    return [{'slug': data['batch_id'], 'status': 'open'}]\n",
            encoding="utf-8",
        )
        m_typed = _load_module(typed_file, mod_typed)
        typed_pipe = Pipeline(
            "w3c2c.typed_gate",
            inputs={
                "feed": Read.file("feed.json", model=FeedPayloadModel),
                "services": Read(ServiceV1),
            },
            output=Emit("w3c2c.ticket"),
            fn=m_typed.reduce,
        )

        # Referenced-but-missing BEFORE write_types: plan diagnoses, stage refuses pre-submission!
        missing_plan = typed_pipe.plan(cx, cli_target="typed_gate.py:typed_pipe")
        assert missing_plan.type_drift is not None
        assert missing_plan.type_drift.status == "missing"
        assert missing_plan.type_drift.drifted is True
        assert any(d.kind == "missing_file" for d in missing_plan.type_drift.diffs)
        assert not (tmp_path / "typed_gate_types.py").exists()

        cas_calls: list[str] = []
        orig_post = client.post

        def _spy_post(url: str, *args: Any, **kwargs: Any) -> Any:
            if "/write" in str(url) or "/bodies" in str(url) or "/propose" in str(url):
                cas_calls.append(str(url))
            return orig_post(url, *args, **kwargs)

        monkeypatch.setattr(client, "post", _spy_post)
        with pytest.raises(PipelineError) as missing_exc:
            with cx.tx(because="Should refuse missing generated types") as tx_miss:
                tx_miss.stage(typed_pipe)
        msg_miss = str(missing_exc.value)
        assert "pipe.write_types(cx)" in msg_miss
        assert "cruxible pipeline plan" in msg_miss
        assert "--write-types" in msg_miss
        assert cas_calls == [], f"Expected zero CAS/write calls on missing types, got {cas_calls}"
        monkeypatch.setattr(client, "post", orig_post)

        # Explicitly generate types via pipe.write_types(cx).
        gen: PipelineTypesResult = typed_pipe.write_types(cx)
        assert gen.path == (tmp_path / "typed_gate_types.py").resolve()
        assert gen.written is True
        assert "TicketRow" in gen.symbols
        assert "ServicesInputRow" in gen.symbols
        assert "FeedFilePayload" in gen.symbols
        assert "PipelineHold" in gen.symbols
        assert 'Literal["open", "triaged", "closed"]' in gen.source
        assert 'Literal["low", "high"]' in gen.source

        # Current generated types pass plan and stage cleanly.
        current_plan = typed_pipe.plan(cx)
        assert current_plan.type_drift is not None
        assert current_plan.type_drift.status == "current"
        assert current_plan.type_drift.drifted is False
        assert set(current_plan.type_drift.referenced_symbols) == {
            "FeedFilePayload",
            "ServicesInputRow",
            "TicketRow",
        }

        # 3. Unrelated schema change (staged in same tx AND accepted) MUST NOT trigger drift!
        with cx.tx(because="Unrelated schema + stage typed pipeline") as tx_unrel:
            tx_unrel.schema(UnrelatedNote)
            tx_unrel.stage(typed_pipe)
        assert tx_unrel.receipt is not None and tx_unrel.receipt.status == "accepted"
        cx.refresh()

        with cx.tx(because="Accept another unrelated schema") as tx_unrel2:
            tx_unrel2.schema(UnrelatedBadge)
        assert tx_unrel2.receipt is not None and tx_unrel2.receipt.status == "accepted"
        cx.refresh()

        after_unrel_plan = typed_pipe.plan(cx)
        assert after_unrel_plan.type_drift is not None
        assert after_unrel_plan.type_drift.status == "current"

        # 4. Same-tx schema enum change affecting this pipeline MUST trigger drift refusal
        #    BEFORE submission, without rewriting the generated types file!
        types_before = gen.path.read_text(encoding="utf-8")
        cas_calls.clear()
        monkeypatch.setattr(client, "post", _spy_post)
        with pytest.raises(PipelineError) as same_tx_exc:
            with cx.tx(because="Migrate enum in same tx without regenerating types") as tx_same:
                tx_same.schema(TicketV2)
                tx_same.stage(typed_pipe)
        same_tx_msg = str(same_tx_exc.value)
        assert "escalated" in same_tx_msg
        assert "pipe.write_types(cx)" in same_tx_msg
        assert "--write-types" in same_tx_msg
        assert cas_calls == [], f"Expected zero writes on same-tx drift, got {cas_calls}"
        assert gen.path.read_text(encoding="utf-8") == types_before
        monkeypatch.setattr(client, "post", orig_post)

        # 5. Accept the enum change (adding 'escalated' to w3c2c.ticket.status):
        #    plan MUST remain available for diagnosis, report the exact changed enum member,
        #    and NEVER rewrite typed_gate_types.py!
        with cx.tx(because="Add escalated enum member to w3c2c.ticket.status") as tx_mig:
            tx_mig.schema(TicketV2)
        assert tx_mig.receipt is not None and tx_mig.receipt.status == "accepted"
        cx.refresh()

        drifted_plan = typed_pipe.plan(cx, cli_target="typed_gate.py:typed_pipe")
        drift: PipelineTypeDriftReport | None = drifted_plan.type_drift
        assert drift is not None
        assert drift.status == "stale"
        assert drift.drifted is True
        enum_diffs = [d for d in drift.diffs if d.kind == "enum_mismatch"]
        assert len(enum_diffs) == 1
        assert enum_diffs[0].symbol == "TicketRow"
        assert enum_diffs[0].field == "status"
        assert "escalated" in enum_diffs[0].detail
        assert gen.path.read_text(encoding="utf-8") == types_before

        # Stale generated types MUST be refused BEFORE proposal submission on tx.stage(...)
        cas_calls.clear()
        monkeypatch.setattr(client, "post", _spy_post)
        with pytest.raises(PipelineError) as stale_exc:
            with cx.tx(because="Should refuse stale enum types") as tx_stale:
                tx_stale.stage(typed_pipe)
        stale_msg = str(stale_exc.value)
        assert "escalated" in stale_msg
        assert "pipe.write_types(cx)" in stale_msg
        assert "cruxible pipeline plan" in stale_msg
        assert "--write-types" in stale_msg
        assert cas_calls == [], f"Expected zero CAS/write calls on stale types, got {cas_calls}"
        assert gen.path.read_text(encoding="utf-8") == types_before
        monkeypatch.setattr(client, "post", orig_post)

        # Explicitly regenerate via pipe.write_types(cx) -> now current and staging succeeds!
        regen = typed_pipe.write_types(cx)
        assert regen.written is True
        assert '"escalated"' in regen.source
        assert typed_pipe.write_types(cx).written is False  # idempotent when unchanged

        rechecked = typed_pipe.plan(cx)
        assert rechecked.type_drift is not None
        assert rechecked.type_drift.status == "current"
        with cx.tx(because="Stage after regenerating types") as tx_ok:
            tx_ok.stage(typed_pipe)
        assert tx_ok.receipt is not None and tx_ok.receipt.status == "accepted"
    finally:
        sys.modules.pop(mod_plain, None)
        sys.modules.pop(mod_typed, None)


def test_unused_stale_generated_types_permitted_cleanly(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """An unused (even stale) generated types file or unused import never blocks staging."""
    client, instance_id, _ = playbill_http
    workspace = tmp_path / "ws_unused"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)

    with cx.tx(because="Seed TicketV2 schema") as tx:
        tx.schema(TicketV2)
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    cx.refresh()

    mod_name = "w3c2c_unused_types_mod"
    try:
        # Deliberately stale generated types file (missing 'escalated')
        stale_types = tmp_path / "unused_gate_types.py"
        stale_types.write_text(
            "# cruxible-pipeline-types-v1\n"
            "# pipeline: w3c2c.unused_gate\n"
            "from typing import Literal, TypedDict\n\n"
            "class TicketRow(TypedDict):\n"
            "    slug: str\n"
            "    status: Literal['open', 'closed']\n",
            encoding="utf-8",
        )
        # Reducer imports TicketRow under TYPE_CHECKING, does NOT reference it in annotations!
        reducer_file = tmp_path / "unused_gate.py"
        reducer_file.write_text(
            "from __future__ import annotations\n"
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from unused_gate_types import TicketRow\n\n"
            "def reduce(feed):\n"
            "    data = feed.json()\n"
            "    return [{'slug': data['slug'], 'status': 'escalated'}]\n",
            encoding="utf-8",
        )
        mod = _load_module(reducer_file, mod_name)
        pipe = Pipeline(
            "w3c2c.unused_gate",
            inputs={"feed": Read.file("feed.json")},
            output=Emit("w3c2c.ticket"),
            fn=mod.reduce,
        )
        plan = pipe.plan(cx)
        assert plan.type_drift is not None
        assert plan.type_drift.status == "not_referenced"
        assert plan.type_drift.drifted is False
        with cx.tx(because="Stage pipeline with unused stale types import") as tx_stage:
            tx_stage.stage(pipe)
        assert tx_stage.receipt is not None and tx_stage.receipt.status == "accepted"
    finally:
        sys.modules.pop(mod_name, None)


def test_transitive_nested_enum_drift_relative_imports_and_zero_pagination_short_circuit(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Findings #9 & #10: nested multi-target enum drift, relative import alias, zero pagination."""
    from cruxible_client.authoring.pipeline_types import check_pipeline_types_drift

    client, instance_id, _ = playbill_http
    workspace = tmp_path / "ws_nested_rel"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)

    with cx.tx(because="Seed TicketV1 and ServiceV1") as tx:
        tx.schema(TicketV1, ServiceV1)
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    cx.refresh()

    pkg_dir = tmp_path / "relpkg"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")

    mod_multi = "relpkg.multi_gate"
    mod_rel = "relpkg.rel_gate"
    mod_unann = "w3c2c_unannotated_shortcircuit_mod"
    try:
        # Finding #10: Unannotated reducer MUST make ZERO ClaimType pagination calls!
        unann_file = tmp_path / "unannotated_gate.py"
        unann_file.write_text(
            "def reduce(feed):\n"
            "    data = feed.json()\n"
            "    return [{'slug': data['slug'], 'status': 'open'}]\n",
            encoding="utf-8",
        )
        m_unann = _load_module(unann_file, mod_unann)
        unann_pipe = Pipeline(
            "w3c2c.unann_gate",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(TicketV1),
            fn=m_unann.reduce,
        )
        orient_sections: list[str] = []
        orig_orient = cx._client.orient  # noqa: SLF001

        def _spy_orient(*args: Any, **kwargs: Any) -> Any:
            if "section" in kwargs and kwargs["section"] is not None:
                orient_sections.append(str(kwargs["section"]))
            return orig_orient(*args, **kwargs)

        monkeypatch.setattr(cx._client, "orient", _spy_orient)  # noqa: SLF001
        drift_unann = check_pipeline_types_drift(cx, unann_pipe)
        assert drift_unann.status == "not_referenced"
        assert "claim_types" not in orient_sections, orient_sections
        plan_unann = unann_pipe.plan(cx)
        assert plan_unann.type_drift is not None
        assert plan_unann.type_drift.status == "not_referenced"
        assert "claim_types" not in orient_sections, orient_sections
        monkeypatch.setattr(cx._client, "orient", orig_orient)  # noqa: SLF001

        # Finding #9A: Multi-target output TypedDict (only top-level MultiOutput annotated)
        # catches stale nested row enum on TicketRow!
        multi_file = pkg_dir / "multi_gate.py"
        multi_file.write_text(
            "from __future__ import annotations\n"
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from .multi_gate_types import W3c2cMultiGateOutput\n\n"
            "def reduce(feed) -> W3c2cMultiGateOutput:\n"
            "    data = feed.json()\n"
            "    return {\n"
            "        'tickets': [{'slug': data['slug'], 'status': 'open'}],\n"
            "        'services': [{'slug': data['slug'], 'tier': 'gold'}],\n"
            "    }\n",
            encoding="utf-8",
        )
        # Finding #9B: Relative module alias import `from . import rel_gate_types as gt`!
        rel_file = pkg_dir / "rel_gate.py"
        rel_file.write_text(
            "from __future__ import annotations\n"
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from . import rel_gate_types as gt\n\n"
            "def reduce(feed) -> list[gt.TicketRow]:\n"
            "    data = feed.json()\n"
            "    return [{'slug': data['slug'], 'status': 'open'}]\n",
            encoding="utf-8",
        )
        m_multi = _load_module(multi_file, mod_multi)
        m_rel = _load_module(rel_file, mod_rel)

        multi_pipe = Pipeline(
            "w3c2c.multi_gate",
            inputs={"feed": Read.file("feed.json")},
            outputs={
                "tickets": Emit("w3c2c.ticket"),
                "services": Emit("w3c2c.service"),
            },
            fn=m_multi.reduce,
        )
        rel_pipe = Pipeline(
            "w3c2c.rel_gate",
            inputs={"feed": Read.file("feed.json")},
            output=Emit("w3c2c.ticket"),
            fn=m_rel.reduce,
        )

        # Generate current types for both pipelines -> both report 'current'!
        multi_gen = multi_pipe.write_types(cx)
        assert multi_gen.written is True
        assert "W3c2cMultiGateOutput" in multi_gen.symbols
        assert "TicketsRow" in multi_gen.symbols or "TicketRow" in multi_gen.symbols
        rel_gen = rel_pipe.write_types(cx)
        assert rel_gen.written is True

        assert multi_pipe.plan(cx).type_drift.status == "current"  # type: ignore[union-attr]
        assert rel_pipe.plan(cx).type_drift.status == "current"  # type: ignore[union-attr]

        # Evolve TicketV1 -> TicketV2 (adds 'escalated' enum member)!
        with cx.tx(because="Add escalated enum member to w3c2c.ticket.status") as tx2:
            tx2.schema(TicketV2)
        assert tx2.receipt is not None and tx2.receipt.status == "accepted"
        cx.refresh()

        # Multi-target output MUST detect stale nested row enum (NOT 'current')!
        multi_drift = multi_pipe.plan(cx).type_drift
        assert multi_drift is not None
        assert multi_drift.status == "stale", multi_drift
        assert any(
            d.kind == "enum_mismatch" and d.field == "status" and "escalated" in d.detail
            for d in multi_drift.diffs
        ), multi_drift.diffs
        with pytest.raises(PipelineError, match="escalated"):
            with cx.tx(because="Must refuse stale nested multi-target output") as tx_bad_m:
                tx_bad_m.stage(multi_pipe)

        # Relative alias import `from . import rel_gate_types as gt` MUST detect stale enum!
        rel_drift = rel_pipe.plan(cx).type_drift
        assert rel_drift is not None
        assert rel_drift.status == "stale", rel_drift
        assert any(
            d.kind == "enum_mismatch" and d.field == "status" and "escalated" in d.detail
            for d in rel_drift.diffs
        ), rel_drift.diffs
        with pytest.raises(PipelineError, match="escalated"):
            with cx.tx(because="Must refuse stale relative-import types") as tx_bad_r:
                tx_bad_r.stage(rel_pipe)

        # Regenerating restores 'current' for both!
        multi_pipe.write_types(cx)
        rel_pipe.write_types(cx)
        assert multi_pipe.plan(cx).type_drift.status == "current"  # type: ignore[union-attr]
        assert rel_pipe.plan(cx).type_drift.status == "current"  # type: ignore[union-attr]
    finally:
        sys.modules.pop(mod_multi, None)
        sys.modules.pop(mod_rel, None)
        sys.modules.pop(mod_unann, None)


def test_read_model_strict_synthesis_constant_claim_type_requests_across_vocabulary_sizes(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 Medium #7: Strict Read(Model) synthesis uses known_predicates in O(|model fields|),
    making ZERO orient(section='claim_types') pages at both small and 10x larger vocabularies.
    """
    import cruxible_client.contracts._read_limits as read_limits

    client, instance_id, _ = playbill_http
    workspace = tmp_path / "ws_r2_m7"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)

    mod_name = "w3c2c_r2_m7_read_model_mod"
    reducer_file = tmp_path / "r2_m7_read_model.py"
    reducer_file.write_text(
        "def reduce_tickets(tickets):\n"
        "    return [\n"
        "        {'slug': row['subject_id'], 'status': row['status']}\n"
        "        for row in tickets\n"
        "    ]\n",
        encoding="utf-8",
    )
    mod = _load_module(reducer_file, mod_name)

    def _add_noise_predicates(start_idx: int, count: int, *, include_ticket: bool) -> None:
        annotations: dict[str, Any] = {
            f"field_{idx:03d}": str for idx in range(start_idx, start_idx + count)
        }
        noise_model = type(
            f"NoiseKind{start_idx}",
            (Subject,),
            {
                "__subject_kind__": f"noise.item_{start_idx}",
                "__annotations__": annotations,
            },
        )
        with cx.tx(because=f"Seed {count} unrelated ClaimTypes ({start_idx}..)") as tx:
            if include_ticket:
                tx.schema(TicketV1, noise_model)
            else:
                tx.schema(noise_model)
        assert tx.receipt is not None and tx.receipt.status == "accepted"
        cx.refresh()

    def _measure_staging_reads() -> tuple[int, int]:
        pipe = Pipeline(
            "w3c2c.r2_m7_read_model",
            inputs={"tickets": Read(TicketV1)},
            output=Emit(TicketV1),
            fn=mod.reduce_tickets,
        )
        orient_ct_calls = 0
        get_ct_calls = 0
        orig_orient = cx._client.orient  # noqa: SLF001
        orig_get = cx._client.get  # noqa: SLF001

        def _spy_orient(*args: Any, **kwargs: Any) -> Any:
            nonlocal orient_ct_calls
            if kwargs.get("section") == "claim_types":
                orient_ct_calls += 1
            return orig_orient(*args, **kwargs)

        def _spy_get(*args: Any, **kwargs: Any) -> Any:
            nonlocal get_ct_calls
            req = kwargs.get("request")
            if req is not None and str(getattr(req, "ref", "")).startswith("ClaimType:"):
                get_ct_calls += 1
            return orig_get(*args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(read_limits, "ORIENT_MAX_LIMIT", 10)
            mp.setattr(cx._client, "orient", _spy_orient)  # noqa: SLF001
            mp.setattr(cx._client, "get", _spy_get)  # noqa: SLF001
            with cx.tx(because="Measure strict Read(Model) synthesis", dry_run=True) as tx_s:
                tx_s.stage(pipe, line_name="w3c2c.r2_m7_read_model", expires="P7D")
            assert tx_s.receipt is not None and tx_s.receipt.status == "would_accept"
        return orient_ct_calls, get_ct_calls

    try:
        _add_noise_predicates(0, 20, include_ticket=True)
        small_orient, small_gets = _measure_staging_reads()

        _add_noise_predicates(20, 180, include_ticket=False)
        large_orient, large_gets = _measure_staging_reads()

        assert small_orient == 0, f"Small vocab paginated claim_types: {small_orient}"
        assert large_orient == 0, f"Large vocab paginated claim_types: {large_orient}"
        assert small_gets == large_gets, (
            f"ClaimType get() count grew with unrelated vocabulary: {small_gets} -> {large_gets}"
        )
    finally:
        sys.modules.pop(mod_name, None)


@pytest.mark.parametrize("module", ["schema", ".models", "schema_types"])
def test_split_schema_rows_follow_pending_transaction_types(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
    module: str,
) -> None:
    from cruxible_client.authoring.schema import compile_subject_schema
    from cruxible_client.authoring.schema_stub import render_schema_stub, write_schema_stub_to
    from cruxible_client.contracts.orient import OrientSubjectKind

    client, instance_id, _ = playbill_http
    cx = _connect(client, instance_id, tmp_path)
    if module.startswith("."):
        (tmp_path / "__init__.py").touch()
    compilation = compile_subject_schema([TicketV1])
    stub = render_schema_stub(
        [ct.claim_type.model_dump(mode="json") for ct in compilation.claim_types],
        subject_kinds=[
            OrientSubjectKind(kind="w3c2c.ticket", rule="keys", keys=("w3c2c.ticket.slug",))
        ],
    )
    main, companion = write_schema_stub_to(
        tmp_path / ("models.py" if module == ".models" else "schema.py"), stub
    )
    assert companion is not None
    original = (main.read_bytes(), companion.read_bytes())
    reducer = tmp_path / "ticket_reducer.py"
    reducer.write_text(
        "from __future__ import annotations\n"
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        f"    from {module} import TicketRow as Row\n"
        "def resolve(feed) -> list[Row]:\n"
        "    return [{'slug': feed.json()['slug'], 'status': 'closed'}]\n",
        encoding="utf-8",
    )
    mod = _load_module(reducer, "w3c2c_split_schema")
    try:
        pipe = Pipeline(
            "w3c2c.resolve",
            inputs={"feed": Read.file("feed.json")},
            output=Emit("w3c2c.ticket"),
            fn=mod.resolve,
        )
        with cx.tx(because="Stage the new typed output and its reducer together") as tx:
            tx.schema(TicketV1)
            tx.stage(pipe)
        assert tx.receipt is not None and tx.receipt.status == "accepted"
        cx.refresh()
        drift = pipe.plan(cx).type_drift
        assert drift is not None and drift.status == "current"
        assert drift.referenced_symbols == ("TicketRow",)
        with pytest.raises(PipelineError, match="escalated") as stale:
            with cx.tx(because="The annotation does not match the new enum") as edit:
                edit.schema(TicketV2)
                edit.stage(pipe)
        assert "cruxible stub --out" in str(stale.value)
        assert (main.read_bytes(), companion.read_bytes()) == original
        if module == "schema":
            companion.write_bytes(original[1].replace(b', "TicketRow"]', b"]"))
            hidden = pipe.plan(cx).type_drift
            assert hidden is not None and hidden.status == "missing"
        companion.unlink()
        missing = pipe.plan(cx).type_drift
        assert missing is not None and missing.status == "missing"
    finally:
        sys.modules.pop(mod.__name__, None)


def test_stage_batches_wide_model_schema_with_pending_field(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, instance_id, _ = playbill_http
    cx = _connect(client, instance_id, tmp_path)
    kind = "w3c2c.wide"
    fields = {f"column_{i}": str for i in range(12)}

    def model_with(columns: dict[str, type[str]]) -> type[Subject]:
        return type("Wide", (Subject,), {"kind": kind, "__annotations__": columns})

    with cx.tx(because="Accept the original wide model") as seed:
        seed.schema(model_with(fields), TicketV1)
    cx.refresh()
    expanded = model_with({**fields, "added": str})
    reducer = tmp_path / "wide_reducer.py"
    reducer.write_text("def summarize(rows):\n    return []\n", encoding="utf-8")
    mod = _load_module(reducer, "w3c2c_wide_reducer")
    try:
        pipe = Pipeline(
            "w3c2c.wide_read",
            inputs={"rows": Read(expanded)},
            output=Emit(TicketV1),
            fn=mod.summarize,
        )
        batches = []
        serial = []
        transport = cx._client  # noqa: SLF001
        get = transport.get
        get_batch = transport.get_batch

        def spy_get(*args: Any, **kwargs: Any) -> Any:
            ref = kwargs["request"].ref
            if ref.startswith(("SubjectKind:", "ClaimType:")):
                serial.append(ref)
            return get(*args, **kwargs)

        def spy_batch(*args: Any, **kwargs: Any) -> Any:
            req = kwargs["request"]
            if any(ref.startswith(f"ClaimType:{kind}.") for ref in req.refs):
                batches.append(req)
            return get_batch(*args, **kwargs)

        with cx.tx(because="Stage with one new field", dry_run=True) as tx:
            tx.schema(expanded)
            with monkeypatch.context() as mp:
                mp.setattr(transport, "get", spy_get)
                mp.setattr(transport, "get_batch", spy_batch)
                tx.stage(pipe)
        assert tx.receipt is not None and tx.receipt.status == "would_accept"
        assert serial == []
        assert len(batches) == 1
        assert batches[0].at == cx.coordinate.git_oid
        assert batches[0].allow_missing
        assert {f"ClaimType:{kind}.{name}" for name in fields} <= set(batches[0].refs)
        assert f"ClaimType:{kind}.added" not in batches[0].refs

        # Chunking respects GET_BATCH_MAX_REFS and non-missing ReadRefusalError propagates.
        from cruxible_client.contracts.errors import ReadRefusalError

        chunked_batches: list[Any] = []

        def spy_chunked(*args: Any, **kwargs: Any) -> Any:
            req = kwargs["request"]
            if any(ref.startswith(f"ClaimType:{kind}.") for ref in req.refs):
                chunked_batches.append(req)
            return get_batch(*args, **kwargs)

        with cx.tx(because="Stage with tight batch chunk cap", dry_run=True) as tx_chunk:
            tx_chunk.schema(expanded)
            with monkeypatch.context() as mp:
                mp.setattr("cruxible_client.contracts.get_reads.GET_BATCH_MAX_REFS", 4)
                mp.setattr(transport, "get", spy_get)
                mp.setattr(transport, "get_batch", spy_chunked)
                tx_chunk.stage(pipe)
        assert tx_chunk.receipt is not None and tx_chunk.receipt.status == "would_accept"
        assert len(chunked_batches) >= 3
        assert all(len(req.refs) <= 4 for req in chunked_batches)

        def fail_batch(*args: Any, **kwargs: Any) -> Any:
            raise ReadRefusalError(
                "cruxible.read.coordinate_unknown",
                "unknown coordinate",
                repair_line="Use a valid coordinate",
            )

        with pytest.raises(ReadRefusalError, match="unknown coordinate"):
            with cx.tx(because="Propagate non-missing batch errors", dry_run=True) as tx_err:
                with monkeypatch.context() as mp:
                    mp.setattr(transport, "get_batch", fail_batch)
                    tx_err.stage(pipe)
    finally:
        sys.modules.pop(mod.__name__, None)
