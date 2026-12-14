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
