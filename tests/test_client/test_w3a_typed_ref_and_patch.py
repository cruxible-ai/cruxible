"""Tests for W3A-1 typed Ref(Model, id), _model propagation, and tx.update(ref, patch)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, ClassVar, Literal, TypedDict

import pytest
from fastapi.testclient import TestClient

import cruxible_client
from cruxible_client import Cruxible, CruxibleClient, Field, Ref, Subject, cite, ref
from cruxible_client.authoring.schema_stub import render_schema_stub
from cruxible_client.contracts.claim_type_inputs import ClaimTypeInputRecord, lower_claim_type_input
from cruxible_client.contracts.orient import OrientSubjectKind
from cruxible_client.contracts.shapes import EnumType
from tests.test_server.conftest import playbill_http  # noqa: F401

_HAS_PYRIGHT = shutil.which("pyright") is not None


class Maintainer(Subject):
    kind: ClassVar[str] = "w3a.maintainer"
    handle: Annotated[str, Field(key=True)]
    display_name: str | None = None


class Advisory(Subject):
    kind: ClassVar[str] = "w3a.advisory"
    status: Literal["affected", "clear", "contested"] | None = None
    tags: list[str] = []


class Waiver(Subject):
    kind: ClassVar[str] = "w3a.waiver"
    status: Literal["active", "revoked"] | None = None
    reviewers: list[Ref[Maintainer]] = []


class MintedNote(Subject):
    kind: ClassVar[str] = "w3a.minted_note"
    minted: ClassVar[bool] = True
    body: str | None = None


class WaiverPatch(TypedDict, total=False):
    __cruxible_subject__: Waiver
    status: Literal["active", "revoked"] | None
    reviewers: list[Ref[Maintainer]]


class AdvisoryPatch(TypedDict, total=False):
    __cruxible_subject__: Advisory
    status: Literal["affected", "clear", "contested"] | None
    tags: list[str]


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    workspace.mkdir(parents=True, exist_ok=True)
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 12, 14, 12, tzinfo=UTC),
    )


def test_ref_accepts_subject_class_preserves_string_compat_and_refuses_invalid() -> None:
    typed = Ref(Waiver, "adv-1")
    via_helper = ref(Waiver, "adv-1")
    via_cls = Waiver.ref_for("adv-1")
    via_instance = Waiver(id="adv-1").ref
    untyped_pair = Ref("w3a.waiver", "adv-1")
    untyped_single = Ref("w3a.waiver/adv-1")

    assert typed.kind == "w3a.waiver"
    assert typed.id == "adv-1"
    assert typed.canonical == "w3a.waiver/adv-1"
    assert typed._model is Waiver  # noqa: SLF001
    assert via_helper._model is Waiver  # noqa: SLF001
    assert via_cls._model is Waiver  # noqa: SLF001
    assert via_instance._model is Waiver  # noqa: SLF001
    assert untyped_pair._model is None  # noqa: SLF001
    assert untyped_single._model is None  # noqa: SLF001

    assert typed == via_helper == via_cls == via_instance == untyped_pair == untyped_single
    assert typed == "w3a.waiver/adv-1"
    assert hash(typed) == hash(untyped_pair) == hash(untyped_single)

    # Reject non-Subject classes and base Subject class cleanly.
    for bad_cls in (int, dict, object, Subject):
        with pytest.raises(TypeError, match="concrete Subject subclass"):
            Ref(bad_cls, "id-1")  # type: ignore[call-overload]

    with pytest.raises(TypeError, match="requires a subject_id"):
        Ref(Waiver)  # type: ignore[call-overload]

    with pytest.raises(TypeError, match="str subject_id"):
        Ref(Waiver, 42)  # type: ignore[call-overload]

    with pytest.raises(TypeError, match="Subject subclass or kind/ref string"):
        Ref(123, "id-1")  # type: ignore[call-overload]

    with pytest.raises(ValueError, match="must not contain '/'"):
        Ref(Waiver, "w3a.waiver/adv-1")

    with pytest.raises(ValueError, match="invalid subject reference"):
        Ref(Waiver, "   ")


def test_tx_update_infers_model_from_typed_ref_across_put_patch_kwargs_and_reads(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, workspace)
    notes_file = workspace / "security.md"
    notes_file.write_text("Line 1: exception approved for adv-1.\n", encoding="utf-8")

    with cx.tx(because="Seed W3A typed ref vocabulary") as tx:
        tx.schema(Maintainer, Advisory, Waiver, MintedNote)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    # Same-tx pending Ref from tx.put() (keyed, default-id, and minted) carries _model.
    with cx.tx(because="Seed subjects and patch via typed Ref") as tx:
        alice = tx.put(Maintainer(handle="alice", display_name="Alice"))
        minted = tx.put(MintedNote())
        waiver_pending = tx.put(Waiver(id="adv-1"))
        assert alice._model is Maintainer  # noqa: SLF001
        assert minted._model is MintedNote  # noqa: SLF001
        assert waiver_pending._model is Waiver  # noqa: SLF001

        # Update pending ref via kwargs without repeating model.
        updated_pending = tx.update(
            waiver_pending,
            status="active",
            reviewers=[alice],
            role="normative",
            cite=cite(notes_file, lines=(1, 1)),
        )
        assert updated_pending._model is Waiver  # noqa: SLF001
        tx.update(minted, body="patched-in-same-tx")
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    assert not alice.pending and alice._model is Maintainer  # noqa: SLF001
    assert not minted.pending and minted._model is MintedNote  # noqa: SLF001

    # Read back typed Subject; Ref fields carry target _model too.
    got_waiver = cx.get(Waiver, "adv-1")
    assert got_waiver.status == "active"
    assert len(got_waiver.reviewers) == 1
    reviewer_ref = got_waiver.reviewers[0]
    assert reviewer_ref._model is Maintainer  # noqa: SLF001
    assert cx.get(MintedNote, minted).body == "patched-in-same-tx"

    # Update via Ref(Model, id) + TypedDict patch, and via read-back Ref + kwargs.
    with cx.tx(because="Apply TypedDict patch and read-back ref kwargs") as tx:
        res_ref = tx.update(Ref(Waiver, "adv-1"), WaiverPatch(status="revoked"))
        assert res_ref._model is Waiver  # noqa: SLF001
        tx.update(reviewer_ref, display_name="Alice M.")
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    assert cx.get(Waiver, "adv-1").status == "revoked"
    assert cx.get(Maintainer, alice).display_name == "Alice M."

    # Backwards-compatible 2-arg form works with bare string ID and untyped Ref("kind", "id").
    with cx.tx(because="Legacy 2-arg update with bare string ID") as tx:
        r1 = tx.update(Waiver, "adv-1", status="active")
        assert r1._model is Waiver  # noqa: SLF001
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    assert cx.get(Waiver, "adv-1").status == "active"

    with cx.tx(because="Legacy 2-arg update with untyped string Ref") as tx:
        r2 = tx.update(Waiver, Ref("w3a.waiver", "adv-1"), WaiverPatch(status="revoked"))
        assert r2._model is Waiver  # noqa: SLF001
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    assert cx.get(Waiver, "adv-1").status == "revoked"

    # Refusals: untyped Ref in 1-arg form, mismatched patch fields/enums, mismatched model/ref.
    with cx.tx(because="Validation refusals", dry_run=True) as tx:
        with pytest.raises(TypeError, match="requires a typed Ref"):
            tx.update(Ref("w3a.waiver", "adv-1"), status="active")

        with pytest.raises(TypeError, match="Waiver has no field"):
            tx.update(Ref(Waiver, "adv-1"), AdvisoryPatch(tags=["auth"]))

        with pytest.raises(ValueError, match="invalid enum value"):
            tx.update(Ref(Waiver, "adv-1"), AdvisoryPatch(status="affected"))

        with pytest.raises(TypeError, match="expected Ref"):
            tx.update(Advisory, Ref(Waiver, "adv-1"), status="affected")

        with pytest.raises(TypeError, match="patch Mapping"):
            tx.update(Ref(Waiver, "adv-1"), "not-a-mapping")  # type: ignore[call-overload]

        with pytest.raises(TypeError, match="Subject subclass or typed Ref"):
            tx.update(Waiver(id="adv-1"), status="active")  # type: ignore[call-overload]


def test_mypy_and_pyright_check_ref_subject_class_and_typed_tx_update(tmp_path: Path) -> None:
    """Verify Ref(Model, id) and tx.update(ref, ModelPatch(...)) under BOTH mypy and pyright."""
    envelopes = [
        lower_claim_type_input(
            ClaimTypeInputRecord(
                predicate="waiver.status",
                cardinality="one",
                value=EnumType(members=("active", "revoked")),
                description="status",
            ),
            tree={},
        ).model_dump(mode="json"),
        lower_claim_type_input(
            ClaimTypeInputRecord(
                predicate="advisory.status",
                cardinality="one",
                value=EnumType(members=("affected", "clear")),
                description="status",
            ),
            tree={},
        ).model_dump(mode="json"),
        lower_claim_type_input(
            ClaimTypeInputRecord(
                predicate="advisory.tags",
                cardinality="many",
                value="string",
                description="tags",
            ),
            tree={},
        ).model_dump(mode="json"),
    ]
    rendered = render_schema_stub(
        envelopes,
        subject_kinds=[
            OrientSubjectKind(kind="waiver", rule="keys", keys=("waiver.id",)),
            OrientSubjectKind(kind="advisory", rule="keys", keys=("advisory.id",)),
        ],
    )
    assert "Ref(Model, id)" in rendered
    (tmp_path / "schema.py").write_text(rendered, encoding="utf-8")
    if rendered.types_text is not None:
        (tmp_path / "schema_types.py").write_text(rendered.types_text, encoding="utf-8")

    client_root = str(Path(str(cruxible_client.__file__)).resolve().parent.parent)

    good = tmp_path / "good.py"
    good.write_text(
        "from __future__ import annotations\n"
        "from typing import Any, Literal, assert_type\n"
        "from cruxible_client import Ref, Tx, ref\n"
        "from cruxible_client.authoring.schema import SubjectPatch\n"
        "from schema import Advisory, AdvisoryPatch, Waiver, WaiverPatch\n\n"
        "class HandWaiverPatch(SubjectPatch[Waiver], total=False):\n"
        '    status: Literal["active", "revoked"] | None\n\n'
        "def check(tx: Tx) -> None:\n"
        '    w = Ref(Waiver, "adv-1")\n'
        "    assert_type(w, Ref[Waiver])\n"
        '    w2 = ref(Waiver, "adv-1")\n'
        "    assert_type(w2, Ref[Waiver])\n"
        '    untyped = Ref("waiver", "adv-1")\n'
        "    assert_type(untyped, Ref[Any])\n"
        "    covariant: Ref[Waiver | Advisory] = w\n"
        "    _ = covariant\n"
        '    patch: WaiverPatch = {"status": "active"}\n'
        "    r1 = tx.update(w, patch)\n"
        "    assert_type(r1, Ref[Waiver])\n"
        '    r1b = tx.update(w, WaiverPatch(status="active"))\n'
        "    assert_type(r1b, Ref[Waiver])\n"
        '    r1c = tx.update(w, HandWaiverPatch(status="active"))\n'
        "    assert_type(r1c, Ref[Waiver])\n"
        '    r2 = tx.update(w, status="revoked", role="normative")\n'
        "    assert_type(r2, Ref[Waiver])\n"
        '    r3 = tx.update(Waiver, "adv-1", patch)\n'
        "    assert_type(r3, Ref[Waiver])\n"
        '    r4 = tx.update(Waiver, w, status="active")\n'
        "    assert_type(r4, Ref[Waiver])\n"
        '    r5 = tx.update(Waiver, untyped, status="active")\n'
        '    r6 = tx.update(Ref(Advisory, "a-1"), AdvisoryPatch(tags=["ok"]))\n'
        "    assert_type(r6, Ref[Advisory])\n"
        "    _ = r5\n",
        encoding="utf-8",
    )

    bad = tmp_path / "bad.py"
    bad.write_text(
        "from __future__ import annotations\n"
        "from cruxible_client import Ref, Tx\n"
        "from schema import Advisory, AdvisoryPatch, Waiver, WaiverPatch\n\n"
        "def check_bad(tx: Tx) -> None:\n"
        '    wrong_target: Ref[Advisory] = Ref(Waiver, "adv-1")\n'
        '    not_a_subject = Ref(int, "1")\n'
        '    bad_enum: WaiverPatch = {"status": "affected"}\n'
        '    bad_key: WaiverPatch = {"tags": ["auth"]}\n'
        '    wrong_ret: Ref[Advisory] = tx.update(Ref(Waiver, "adv-1"), status="active")\n'
        '    cross_ref = tx.update(Ref(Waiver, "adv-1"), AdvisoryPatch(tags=["wrong"]))\n'
        '    cross_cls = tx.update(Waiver, "adv-1", AdvisoryPatch(tags=["wrong"]))\n'
        '    bad_remove_cite = tx.remove_member(Ref(Advisory, "a-1"), "tags", "x", cite="a.md:1")\n'
        "    _ = (\n"
        "        wrong_target, not_a_subject, bad_enum, bad_key,\n"
        "        wrong_ret, cross_ref, cross_cls, bad_remove_cite,\n"
        "    )\n",
        encoding="utf-8",
    )

    # 1. Verify mypy
    mypy_env_args = [
        sys.executable,
        "-m",
        "mypy",
        "--no-error-summary",
        "--python-version",
        "3.13",
        "--explicit-package-bases",
    ]
    mypy_env = {"MYPYPATH": f"{tmp_path}:{client_root}", "PATH": os.environ["PATH"]}
    ok_mypy = subprocess.run(
        [*mypy_env_args, str(good)],
        capture_output=True,
        text=True,
        env=mypy_env,
        check=False,
    )
    assert ok_mypy.returncode == 0, ok_mypy.stdout + ok_mypy.stderr

    bad_mypy = subprocess.run(
        [*mypy_env_args, str(bad)],
        capture_output=True,
        text=True,
        env=mypy_env,
        check=False,
    )
    assert bad_mypy.returncode != 0, "expected mypy to reject invalid Ref / WaiverPatch / tx.update"
    mypy_out = bad_mypy.stdout + bad_mypy.stderr
    assert "Waiver" in mypy_out and "Advisory" in mypy_out, mypy_out
    assert "int" in mypy_out, mypy_out
    assert "affected" in mypy_out, mypy_out
    assert "tags" in mypy_out, mypy_out
    assert "AdvisoryPatch" in mypy_out, mypy_out
    assert "remove_member" in mypy_out, mypy_out
    assert len([line for line in mypy_out.splitlines() if "error:" in line]) >= 8, mypy_out

    # 2. Verify pyright
    if not _HAS_PYRIGHT:
        pytest.skip("pyright is not installed")
    config = tmp_path / "pyrightconfig.json"
    config.write_text(
        json.dumps(
            {"extraPaths": [str(tmp_path), client_root], "typeCheckingMode": "basic"},
            indent=2,
        ),
        encoding="utf-8",
    )
    ok_pyright = subprocess.run(
        ["pyright", "--outputjson", "-p", str(config), "--pythonpath", sys.executable, str(good)],
        capture_output=True,
        text=True,
        check=False,
    )
    ok_report = json.loads(ok_pyright.stdout)
    assert ok_report["summary"]["errorCount"] == 0, ok_report["generalDiagnostics"]

    bad_pyright = subprocess.run(
        ["pyright", "--outputjson", "-p", str(config), "--pythonpath", sys.executable, str(bad)],
        capture_output=True,
        text=True,
        check=False,
    )
    bad_report = json.loads(bad_pyright.stdout)
    messages = " | ".join(item["message"] for item in bad_report["generalDiagnostics"])
    assert bad_report["summary"]["errorCount"] >= 8, messages
    assert "affected" in messages, messages
    assert "tags" in messages, messages
    assert "AdvisoryPatch" in messages, messages
    assert "remove_member" in messages, messages
