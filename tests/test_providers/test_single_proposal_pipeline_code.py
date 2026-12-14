"""End-to-end tests for W3C-1 single-proposal CAS pipeline code staging (Slice 3).

Covers:
1. Pure-Python stdlib fast path (``cas_python``) bundled in one atomic WriteRequest
   (ProviderCodeInput + Contracts + Capability + CaptureContract + Procedure + Line + Mandate):
   - ``GOVERNED_WRITE`` can propose (returns ``awaiting_approval`` / ``activation_not_permitted``)
     with ZERO pre-approval execution (proven via side-effect sentinel at module top level).
   - ``proposal review`` (summary, full detail, and rendered text) exposes ``requires_admin=True``,
     ``source_digest``, and the staged ``.py`` source on creation + unified diff on revision.
   - ``GOVERNED_WRITE`` and ``GRAPH_WRITE`` are refused at activation with ``ADMIN`` required.
   - ``ADMIN`` activates cleanly -> ``line.enable()`` -> ``line.run()`` executes inside the
     daemon's shared ``cruxible-provider-runtime`` venv and produces a valid ``ProcedureRun``.
2. Inert wheel staging path (``cas_wheel``):
   - Inert ``.whl`` bytes staged in CAS at propose time with ZERO venv materialization pre-accept.
   - ``GRAPH_WRITE`` activation refused; ``ADMIN`` atomically materializes, verifies, and registers
     the venv before ``main`` advances -> ``line.enable()`` -> ``line.run()`` succeeds.
3. CAS GC protection for accepted Providers and open proposals, plus sweep on withdraw/reject.
4. Dry-run inline base64 zero-CAS-write preview vs live refusal of inline code bytes.
5. Compiler Revision 78 refusal (``provider_code_requires_compiler_upgrade``)
   and Rev 78 -> 79 upgrade.
"""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import sys
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest

from cruxible_client import Cruxible, Field, Subject
from cruxible_client.advanced import (
    CaptureContractInput,
    CaptureContractInputRecord,
)
from cruxible_client.authoring.pipeline import compile_pipeline_definitions
from cruxible_client.contracts._provider_shared import (
    PipelineCasBindingMeta,
    ProviderCasWheelDependencyPin,
)
from cruxible_client.contracts.authoring.inputs import ProviderCodeInput
from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.operational_reads import GetLineCard
from cruxible_client.contracts.text_display import render_review_summary
from cruxible_client.contracts.write import WriteRequest
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.compiler.compiler import COMPILER_REVISION_78, CURRENT_COMPILER
from cruxible_core.errors import PermissionDeniedError
from cruxible_core.providers.cas_code import protected_provider_cas_digests
from cruxible_core.runtime import host_api, playbill_api
from cruxible_core.runtime.permissions import PermissionMode, request_permission_scope
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from tests.test_server.conftest import _fresh_playbill_http, playbill_http  # noqa: F401
from tests.test_server.test_provider_installation import installer_http  # noqa: F401
from tests.test_server.test_provider_publish import publisher  # noqa: F401


class W3CTicket(Subject):
    kind: ClassVar[str] = "w3c.ticket"
    status: Annotated[
        Literal["open", "closed"],
        Field(role="observation", permitted_roles=("observation",), evidence="self"),
    ] = "open"


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _build_cas_python_bundle(
    cx: Cruxible,
    *,
    provider_name: str,
    proc_name: str,
    line_name: str,
    source_bytes: bytes,
    filename: str = "ticket_reducer.py",
    function_name: str = "reduce_tickets",
    inline_for_dry_run: bool = False,
    renew_mandate: bool = False,
) -> list[Any]:
    """Compile a pipeline + ProviderCodeInput(cas_python) into ONE atomic WriteRequest bundle."""
    pipe = cx.pipeline(
        proc_name,
        inputs=cx.file_input(
            "feed",
            path="feed.json",
            capture_contract="w3c.feed_raw",
            logical_source="w3c.feed_src",
        ),
        outputs=W3CTicket.emit(cx, role="observation"),
        fn=lambda feed: [],
    )
    _proc_id, compiled_defs = compile_pipeline_definitions(
        cx,
        pipe,
        bindings={"reduce": f"{provider_name}#reduce"},
        line_name=line_name,
        mandate="settle",
        expires="P14D",
        renew_mandate=renew_mandate,
    )
    cap_name = f"{proc_name}.reduce"
    in_contract = f"{proc_name}.in@1"
    out_contract = f"{proc_name}.out@1"
    record_sets: tuple[str, ...] = ()
    for defn in compiled_defs:
        if getattr(defn, "kind", None) == "capability":
            cap_name = defn.name
            in_contract = defn.in_
            out_contract = defn.out
        elif getattr(defn, "kind", None) == "capture_contract":
            cc = defn.capture_contract
            if getattr(cc, "layout", None) is not None and cc.layout.records:
                record_sets = tuple(cc.layout.records.keys())
    digest = _sha256(source_bytes)
    provider_code_def = ProviderCodeInput(
        kind="provider_code",
        provider_name=provider_name,
        artifact_kind="cas_python",
        source_digest=digest,
        filename=filename,
        pipeline_binding=PipelineCasBindingMeta(
            function_name=function_name,
            operation_name="reduce",
            serves=(cap_name,),
            input_contract=in_contract,
            output_contract=out_contract,
            out_capture_field="reduced",
            record_sets=record_sets,
            capture_inputs=("feed",),
        ),
        inline_content_base64=(
            base64.b64encode(source_bytes).decode("ascii") if inline_for_dry_run else None
        ),
    )
    return [*compiled_defs, provider_code_def]


def _build_schema3_pipeline_wheel(
    *,
    cx: Cruxible,
    pipe: Any,
    compiled_defs: list[Any],
    provider_name: str,
    version: str,
    source_bytes: bytes,
    function_name: str,
    runtime_wheel: Path,
    work_dir: Path,
) -> tuple[Path, Path]:
    """Build a real schema-3 provider wheel + uv.lock offline without installing anything."""
    from cruxible_client.contracts.authoring.inputs import lower_authoring_input
    from cruxible_core.authoring.lowering import _render_contract_member
    from cruxible_core.cli.provider_publish import (
        RUNTIME_REQUIREMENT,
        _pyproject,
        _uv_step,
        packager_command,
        run_packager,
    )

    cap_name = ""
    in_contract = ""
    out_contract = ""
    record_sets: tuple[str, ...] = ()
    declares_contracts: list[dict[str, Any]] = []
    declares_capture_kinds: list[dict[str, Any]] = []
    tree: dict[str, bytes] = {}
    from cruxible_client.contracts.captures import parse_capture_contract, render_capture_contract
    from cruxible_client.contracts.procedures.line_specs import declared_kind

    for defn in compiled_defs:
        if getattr(defn, "kind", None) == "contract":
            payload = lower_authoring_input(defn)
            path, content, _digest = _render_contract_member(payload, tree=tree)
            tree[path] = content
            declares_contracts.append(json.loads(content.decode("utf-8")))
        elif getattr(defn, "kind", None) == "capability":
            cap_name = defn.name
            in_contract = defn.in_
            out_contract = defn.out
        elif getattr(defn, "kind", None) == "capture_contract":
            cc = defn.capture_contract
            if getattr(cc, "layout", None) is not None and cc.layout.records:
                record_sets = tuple(cc.layout.records.keys())
            from cruxible_client.contracts.capture_contract_inputs import (
                lower_capture_contract_input,
            )

            lowered_cc = lower_capture_contract_input(cc)
            cc_bytes = render_capture_contract(lowered_cc)
            kind = declared_kind(
                parse_capture_contract(cc_bytes, path=f"capture-contracts/{cc.name}.json")
            )
            if kind is not None:
                declares_capture_kinds.append(kind.model_dump(mode="json"))

    # Include the accepted CaptureContract w3c.wheel_feed in declares.
    instance = get_playbill_manager().get(cx._instance_id)  # noqa: SLF001
    head_oid = instance.accepted_coordinate().git_oid
    cc_raw = instance.blob_at(head_oid, "capture-contracts/w3c.wheel_feed.json")
    assert cc_raw is not None
    cc_kind = declared_kind(
        parse_capture_contract(cc_raw, path="capture-contracts/w3c.wheel_feed.json")
    )
    if cc_kind is not None:
        declares_capture_kinds.append(cc_kind.model_dump(mode="json"))
    declares_doc = {
        "contracts": declares_contracts,
        "capture_kinds": declares_capture_kinds,
    }

    # Build a @derive-decorated source file so cruxible_provider_runtime.single_file packages it
    # cleanly as a schema-3 wheel (just like a user wheel with third-party dependencies).
    record_key = record_sets[0] if record_sets else "rows"
    wheel_source = (
        "import json\n"
        "from cruxible_provider_runtime import derive, derived_capture\n\n"
        "@derive(\n"
        "    name='reduce',\n"
        f"    serves=[{cap_name!r}],\n"
        f"    input_contract={in_contract!r},\n"
        f"    output_contract={out_contract!r},\n"
        "    capture_inputs=('feed',),\n"
        "    description='Reduce wheel feed into ticket rows',\n"
        ")\n"
        "def reduce_wheel(feed):\n"
        "    d = json.loads(feed.text)\n"
        f"    doc = {{{record_key!r}: [{{'id': d['id'], 'status': d['status']}}]}}\n"
        "    return {'reduced': derived_capture(doc, derived_from=[feed])}\n"
    ).encode("utf-8")
    work_dir.mkdir(parents=True, exist_ok=True)
    pack_file = work_dir / "wheel_reducer.py"
    pack_file.write_bytes(wheel_source)
    (work_dir / "declares.json").write_bytes(canonical_bytes(declares_doc))

    module_name = provider_name.replace("-", "_")
    distribution = provider_name.replace("_", "-")
    staged_wheels = work_dir / "staged-wheels"
    staged_wheels.mkdir(exist_ok=True)
    shutil.copyfile(runtime_wheel, staged_wheels / runtime_wheel.name)

    command = packager_command(
        runtime_wheel=runtime_wheel,
        offline=True,
        find_links=staged_wheels,
    )
    metadata = work_dir / "metadata"
    built = run_packager(
        command,
        (
            "build",
            str(pack_file),
            "--module-name",
            module_name,
            "--distribution",
            distribution,
            "--version",
            version,
            "--declares",
            str(work_dir / "declares.json"),
            "--out",
            str(metadata),
        ),
        file=pack_file,
        cwd=work_dir,
    )
    project = work_dir / distribution
    package = project / "src" / module_name
    package.mkdir(parents=True)
    (package / "__init__.py").write_bytes(wheel_source)
    for item in ("registration.json", "manifest.json"):
        shutil.copyfile(metadata / item, package / item)
    wheels = project / "wheels"
    wheels.mkdir()
    shutil.copyfile(runtime_wheel, wheels / runtime_wheel.name)
    requirement = str(built.get("runtime_requirement") or RUNTIME_REQUIREMENT)
    entry_points = built.get("entry_points") or {}
    (project / "pyproject.toml").write_text(
        _pyproject(
            distribution=distribution,
            version=version,
            module_name=module_name,
            requirement=requirement,
            entry_points=entry_points,
            runtime_wheel=runtime_wheel.name,
            constraint_wheels={},
        ),
        encoding="utf-8",
    )
    _uv_step(
        ("lock", "--python", sys.executable, "--find-links", str(wheels)),
        cwd=project,
        what="uv lock",
    )
    _uv_step(
        ("build", "--wheel"),
        cwd=project,
        what="uv build",
    )
    built_wheel = next((project / "dist").glob("*.whl"))
    return built_wheel, project / "uv.lock"


def test_cas_python_single_proposal_split_trust_review_execute_and_revision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end cas_python: propose -> zero exec -> review diff -> ADMIN activate -> run."""
    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer_key = next(gen)
    try:
        workspace = tmp_path / "ws"
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / "feed.json").write_text(
            json.dumps({"id": "t-1", "status": "closed"}),
            encoding="utf-8",
        )
        host_api.attach_workspace(instance_id, str(workspace))
        operator = get_playbill_manager().provider_runtime_operator()
        monkeypatch.setattr(
            operator,
            "config",
            operator.config.model_copy(
                update={"workspace_allowed_roots": (str(workspace.resolve()),)}
            ),
        )

        transport = CruxibleClient(base_url="http://testserver")
        transport._client._client = test_client  # noqa: SLF001
        cx = Cruxible._from_client(transport, instance_id=instance_id, workspace=workspace)  # noqa: SLF001

        with cx.tx(because="Seed W3CTicket schema and raw feed capture contract") as seed:
            seed.add_definitions(
                CaptureContractInput(
                    kind="capture_contract",
                    capture_contract=CaptureContractInputRecord(
                        name="w3c.feed_raw",
                        shape="http_response",
                        grade="observed",
                    ),
                )
            )
            seed.schema(W3CTicket)

        marker_path = tmp_path / "top_level_executed.marker"
        source_v1 = (
            "from __future__ import annotations\n"
            "import json\n"
            "from pathlib import Path\n"
            "from typing import TYPE_CHECKING\n\n"
            "if TYPE_CHECKING:\n"
            "    from nonexistent_generated_types import TicketHint\n\n"
            f"Path({str(marker_path)!r}).write_text('EXECUTED', encoding='utf-8')\n\n"
            "def reduce_tickets(feed):\n"
            "    data = json.loads(feed.text)\n"
            "    return [{'id': data['id'], 'status': data['status']}]\n"
        ).encode("utf-8")
        digest_v1 = _sha256(source_v1)

        # 1. Dry-run with inline_content_base64 writes ZERO bytes to disk CAS.
        dry_defs = _build_cas_python_bundle(
            cx,
            provider_name="w3c_ticket_prov",
            proc_name="w3c.ticket_pipe",
            line_name="w3c.ticket_line",
            source_bytes=source_v1,
            inline_for_dry_run=True,
        )
        dry_outcome = playbill_api.playbill_write(
            instance_id,
            request=WriteRequest(
                definitions=dry_defs,
                because="Dry-run inline cas_python bundle",
                dry_run=True,
            ),
        )
        assert dry_outcome.status == "would_accept", dry_outcome
        instance = get_playbill_manager().get(instance_id)
        assert instance.body_store().availability(digest_v1) == "missing"
        assert not marker_path.exists()

        # 2. Live write with inline_content_base64 MUST be refused.
        live_inline_outcome = playbill_api.playbill_write(
            instance_id,
            request=WriteRequest(
                definitions=dry_defs,
                because="Live write must not accept inline code bytes",
                dry_run=False,
            ),
        )
        assert live_inline_outcome.status == "refused"
        assert live_inline_outcome.refusal is not None
        assert "inline_code_dry_run_only" in live_inline_outcome.refusal.code

        # 3. Upload .py bytes to CAS, then propose under GOVERNED_WRITE.
        stored = cx._client.store_body(instance_id, source_v1)
        assert stored.digest == digest_v1

        live_defs_v1 = _build_cas_python_bundle(
            cx,
            provider_name="w3c_ticket_prov",
            proc_name="w3c.ticket_pipe",
            line_name="w3c.ticket_line",
            source_bytes=source_v1,
            inline_for_dry_run=False,
        )
        with request_permission_scope(PermissionMode.GOVERNED_WRITE):
            outcome = playbill_api.playbill_write(
                instance_id,
                request=WriteRequest(
                    definitions=live_defs_v1,
                    because="Propose single-proposal cas_python pipeline v1",
                ),
            )
        assert outcome.status == "awaiting_approval", outcome
        assert outcome.proposal is not None
        assert outcome.approval is not None
        assert outcome.approval.reason == "activation_not_permitted"
        proposal_id_v1 = outcome.proposal.proposal_id
        # ZERO pre-approval execution!
        assert not marker_path.exists()

        # 4. Proposal review exposes requires_admin & source diff (summary, detail, text).
        summary = playbill_api.playbill_review_proposal(instance_id, proposal_id_v1, detail=False)
        assert summary.requires_admin is True
        assert len(summary.code_diffs) == 1
        diff_item = summary.code_diffs[0]
        assert diff_item.provider == "w3c_ticket_prov"
        assert diff_item.action == "created"
        assert diff_item.artifact_kind == "cas_python"
        assert diff_item.source_digest == digest_v1
        assert diff_item.diff is not None
        assert "+def reduce_tickets(feed):" in diff_item.diff
        assert summary.code_diff == diff_item.diff

        rendered = render_review_summary(summary)
        assert "[ADMIN REQUIRED]" in rendered
        assert digest_v1 in rendered
        assert "+def reduce_tickets(feed):" in rendered

        full_review = playbill_api.playbill_review_proposal(
            instance_id, proposal_id_v1, detail=True, include_body=True
        )
        assert full_review.requires_admin is True
        assert len(full_review.code_diffs) == 1
        assert full_review.code_diffs[0].source_digest == digest_v1
        assert not marker_path.exists()

        # 5. GOVERNED_WRITE and GRAPH_WRITE are BOTH refused at activation!
        with request_permission_scope(PermissionMode.GOVERNED_WRITE):
            with pytest.raises(PermissionDeniedError):
                playbill_api.playbill_activate(instance_id, proposal_id_v1)

        with request_permission_scope(PermissionMode.GRAPH_WRITE):
            with pytest.raises(PermissionDeniedError) as exc_info:
                playbill_api.playbill_activate(instance_id, proposal_id_v1)
            assert exc_info.value.required_mode == "ADMIN"
        assert not marker_path.exists()

        # 6. ADMIN activates cleanly -> enable -> run inside shared cruxible-provider-runtime venv!
        with request_permission_scope(PermissionMode.ADMIN):
            activated = playbill_api.playbill_activate(instance_id, proposal_id_v1)
        assert activated.status == "accepted"
        # Activation runs static verification only for cas_python; still not executed until run()!
        assert not marker_path.exists()

        line_card = cx.get("Line:w3c.ticket_line").value
        assert isinstance(line_card, GetLineCard)
        assert line_card.procedure == "Procedure:w3c.ticket_pipe"

        cx.line("w3c.ticket_line").enable()
        run_result = cx.line("w3c.ticket_line").run()
        assert run_result.succeeded, run_result
        assert marker_path.exists()
        assert marker_path.read_text(encoding="utf-8") == "EXECUTED"

        tickets = cx.list(W3CTicket)
        assert len(tickets) == 1
        assert tickets[0].status == "closed"

        # 6b. R2 live replay/recovery certification: cold refresh from ledger + second live run!
        instance.refresh()
        (workspace / "feed.json").write_text(
            json.dumps({"id": "t-2", "status": "open"}),
            encoding="utf-8",
        )
        replay_run = cx.line("w3c.ticket_line").run()
        assert replay_run.succeeded, replay_run
        tickets_after_replay = {t.id: t.status for t in cx.list(W3CTicket)}
        assert tickets_after_replay == {"t-1": "closed", "t-2": "open"}

        # 7. Revision produces a unified diff (-old / +new) against predecessor source_digest.
        source_v2 = (
            "from __future__ import annotations\n"
            "import json\n\n"
            "def reduce_tickets(feed):\n"
            "    data = json.loads(feed.text)\n"
            "    return [{'id': data['id'], 'status': 'open'}]\n"
        ).encode("utf-8")
        digest_v2 = _sha256(source_v2)
        cx._client.store_body(instance_id, source_v2)

        live_defs_v2 = _build_cas_python_bundle(
            cx,
            provider_name="w3c_ticket_prov",
            proc_name="w3c.ticket_pipe",
            line_name="w3c.ticket_line",
            source_bytes=source_v2,
            renew_mandate=True,
        )
        with request_permission_scope(PermissionMode.GOVERNED_WRITE):
            rev_outcome = playbill_api.playbill_write(
                instance_id,
                request=WriteRequest(
                    definitions=live_defs_v2,
                    because="Revise cas_python pipeline to force open",
                ),
            )
        assert rev_outcome.status == "awaiting_approval", rev_outcome
        assert rev_outcome.proposal is not None
        rev_summary = playbill_api.playbill_review_proposal(
            instance_id, rev_outcome.proposal.proposal_id, detail=False
        )
        assert rev_summary.requires_admin is True
        assert len(rev_summary.code_diffs) == 1
        rev_diff = rev_summary.code_diffs[0]
        assert rev_diff.action == "revised"
        assert rev_diff.source_digest == digest_v2
        assert rev_diff.predecessor_source_digest == digest_v1
        assert rev_diff.diff is not None
        assert "-    return [{'id': data['id'], 'status': data['status']}]" in rev_diff.diff
        assert "+    return [{'id': data['id'], 'status': 'open'}]" in rev_diff.diff
    finally:
        gen.close()


def test_cas_wheel_single_proposal_deferred_materialization_and_run(
    publisher: tuple[Any, Any, str, Any, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inert .whl staged in CAS: zero venv pre-accept, ADMIN materializes, run succeeds."""
    _http, client, instance_id, _reviewer, runtime_wheel = publisher
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True)
    host_api.attach_workspace(instance_id, str(workspace))
    operator = get_playbill_manager().provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(workspace.resolve()),)}),
    )
    state_root = operator.state_root
    (workspace / "feed.json").write_text(
        json.dumps({"id": "w-1", "status": "closed"}),
        encoding="utf-8",
    )

    cx = Cruxible._from_client(client, instance_id=instance_id, workspace=workspace)  # noqa: SLF001
    with cx.tx(because="Seed W3CTicket schema and wheel feed capture contract") as seed:
        seed.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="w3c.wheel_feed",
                    shape="http_response",
                    grade="observed",
                ),
            )
        )
        seed.schema(W3CTicket)

    source_bytes = (
        "import json\n\n"
        "def reduce_wheel(feed):\n"
        "    d = json.loads(feed.text)\n"
        "    return [{'id': d['id'], 'status': d['status']}]\n"
    ).encode("utf-8")
    pipe = cx.pipeline(
        "w3c.wheel_pipe",
        inputs=cx.file_input(
            "feed",
            path="feed.json",
            capture_contract="w3c.wheel_feed",
            logical_source="w3c.wheel_src",
        ),
        outputs=W3CTicket.emit(cx, role="observation"),
        fn=lambda feed: [],
    )
    _proc_name, full_defs = compile_pipeline_definitions(
        cx,
        pipe,
        bindings={"reduce": "w3c-wheel-prov#reduce"},
        line_name="w3c.wheel_line",
        mandate="settle",
        expires="P14D",
    )
    built_wheel, lock_path = _build_schema3_pipeline_wheel(
        cx=cx,
        pipe=pipe,
        compiled_defs=list(full_defs),
        provider_name="w3c-wheel-prov",
        version="0.1.0",
        source_bytes=source_bytes,
        function_name="reduce_wheel",
        runtime_wheel=runtime_wheel,
        work_dir=tmp_path / "wheel_build",
    )
    wheel_bytes = built_wheel.read_bytes()
    wheel_digest = _sha256(wheel_bytes)
    lock_bytes = lock_path.read_bytes()
    lock_digest = _sha256(lock_bytes)
    runtime_bytes = runtime_wheel.read_bytes()
    runtime_digest = _sha256(runtime_bytes)
    source_digest = _sha256(source_bytes)

    client.store_body(instance_id, wheel_bytes)
    client.store_body(instance_id, lock_bytes)
    client.store_body(instance_id, runtime_bytes)
    client.store_body(instance_id, source_bytes)

    from packaging.utils import parse_wheel_filename

    rt_name, rt_version, _rt_build, _rt_tags = parse_wheel_filename(runtime_wheel.name)
    provider_code_def = ProviderCodeInput(
        kind="provider_code",
        provider_name="w3c-wheel-prov",
        artifact_kind="cas_wheel",
        source_digest=wheel_digest,
        filename=built_wheel.name,
        lock_digest=lock_digest,
        dependency_wheels=(
            ProviderCasWheelDependencyPin(
                name=str(rt_name),
                version=str(rt_version),
                filename=runtime_wheel.name,
                sha256=runtime_digest,
            ),
        ),
        offline=False,
        source_sha256=source_digest,
    )
    all_defs = [*full_defs, provider_code_def]

    envs_dir = state_root / "provider-environments"
    envs_before = sorted(envs_dir.iterdir()) if envs_dir.exists() else []

    # Finding #1: prove ZERO wheel extraction to disk occurs during propose & review!
    from cruxible_core.providers import cas_code as _cas_code_mod
    from cruxible_core.providers import package_metadata as _pkg_meta_mod

    def _forbid_extraction(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("wheel extraction must never occur before approval/activation")

    with monkeypatch.context() as no_extract_patch:
        no_extract_patch.setattr(_pkg_meta_mod, "_unpacked", _forbid_extraction)
        no_extract_patch.setattr(_pkg_meta_mod, "TemporaryDirectory", _forbid_extraction)
        no_extract_patch.setattr(_cas_code_mod.tempfile, "TemporaryDirectory", _forbid_extraction)

        # Propose under GOVERNED_WRITE -> awaiting_approval, ZERO extraction & ZERO venv!
        with request_permission_scope(PermissionMode.GOVERNED_WRITE):
            outcome = playbill_api.playbill_write(
                instance_id,
                request=WriteRequest(
                    definitions=all_defs,
                    because="Propose single-proposal cas_wheel pipeline",
                ),
            )
        assert outcome.status == "awaiting_approval", outcome
        assert outcome.proposal is not None
        assert outcome.approval is not None
        assert outcome.approval.reason == "activation_not_permitted"
        proposal_id = outcome.proposal.proposal_id

        envs_after_propose = sorted(envs_dir.iterdir()) if envs_dir.exists() else []
        assert envs_after_propose == envs_before

        # Review shows requires_admin=True and staged source diff — still ZERO extraction!
        summary = playbill_api.playbill_review_proposal(instance_id, proposal_id, detail=False)
        assert summary.requires_admin is True
        assert len(summary.code_diffs) == 1
        assert summary.code_diffs[0].artifact_kind == "cas_wheel"
        assert summary.code_diffs[0].diff is not None
        assert "+def reduce_wheel(feed):" in summary.code_diffs[0].diff

    # GRAPH_WRITE activation is refused.
    with request_permission_scope(PermissionMode.GRAPH_WRITE):
        with pytest.raises(PermissionDeniedError) as exc_info:
            playbill_api.playbill_activate(instance_id, proposal_id)
        assert exc_info.value.required_mode == "ADMIN"

    # ADMIN activation atomically materializes venv BEFORE main advances!
    with request_permission_scope(PermissionMode.ADMIN):
        activated = playbill_api.playbill_activate(instance_id, proposal_id)
    assert activated.status == "accepted"

    cx.line("w3c.wheel_line").enable()
    run_result = cx.line("w3c.wheel_line").run()
    assert run_result.succeeded, run_result
    tickets = cx.list(W3CTicket)
    assert len(tickets) == 1
    assert tickets[0].status == "closed"

    # Finding #6: accepted CAS wheel venv is RETAINED across both full and bounded custody GC!
    from cruxible_core.service.procedures.provider_installation import service_gc_provider_custody

    instance = get_playbill_manager().get(instance_id)
    cas_deployments = [
        dep
        for dep in operator.deployments.values()
        if dep.environment_pin_key.startswith("cas-wheel-")
    ]
    assert len(cas_deployments) >= 1
    wheel_dep = cas_deployments[0]
    assert wheel_dep.environment_path.is_dir()
    assert wheel_dep.installation_verification is not None
    wheel_lock_hex = wheel_dep.installation_verification.lock_digest.removeprefix("sha256:")

    full_gc = service_gc_provider_custody(instance, operator=operator)
    assert full_gc.skipped_reason is None
    assert wheel_dep.environment_path.is_dir()

    bounded_gc = service_gc_provider_custody(
        instance,
        operator=operator,
        candidate_lock_hashes=(wheel_lock_hex,),
    )
    assert bounded_gc.skipped_reason is None
    assert wheel_dep.environment_path.is_dir()

    # R2 live replay/recovery certification: cold refresh from ledger + second live wheel run!
    instance.refresh()
    (workspace / "feed.json").write_text(
        json.dumps({"id": "w-2", "status": "open"}),
        encoding="utf-8",
    )
    replay_run = cx.line("w3c.wheel_line").run()
    assert replay_run.succeeded, replay_run
    tickets_after_replay = {t.id: t.status for t in cx.list(W3CTicket)}
    assert tickets_after_replay == {"w-1": "closed", "w-2": "open"}


def test_cas_gc_protects_open_and_accepted_and_sweeps_withdrawn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CAS GC protects pending & accepted provider blobs and sweeps unreferenced withdrawn ones."""
    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer_key = next(gen)
    try:
        transport = CruxibleClient(base_url="http://testserver")
        transport._client._client = test_client  # noqa: SLF001
        cx = Cruxible._from_client(transport, instance_id=instance_id, workspace=tmp_path / "ws")  # noqa: SLF001
        with cx.tx(because="Seed schema for GC test") as seed:
            seed.add_definitions(
                CaptureContractInput(
                    kind="capture_contract",
                    capture_contract=CaptureContractInputRecord(
                        name="w3c.feed_raw",
                        shape="http_response",
                        grade="observed",
                    ),
                )
            )
            seed.schema(W3CTicket)

        src_keep = b"def reduce_tickets(feed):\n    return [{'id': 'k1', 'status': 'open'}]\n"
        src_drop = b"def reduce_tickets(feed):\n    return [{'id': 'd1', 'status': 'closed'}]\n"
        digest_keep = _sha256(src_keep)
        digest_drop = _sha256(src_drop)
        cx._client.store_body(instance_id, src_keep)
        cx._client.store_body(instance_id, src_drop)

        # Open proposal A (kept) and open proposal B (to be withdrawn).
        with request_permission_scope(PermissionMode.GOVERNED_WRITE):
            prop_keep = playbill_api.playbill_write(
                instance_id,
                request=WriteRequest(
                    definitions=_build_cas_python_bundle(
                        cx,
                        provider_name="w3c_gc_keep",
                        proc_name="w3c.gc_keep_pipe",
                        line_name="w3c.gc_keep_line",
                        source_bytes=src_keep,
                    ),
                    because="Open proposal whose blob must stay protected",
                ),
            )
            prop_drop = playbill_api.playbill_write(
                instance_id,
                request=WriteRequest(
                    definitions=_build_cas_python_bundle(
                        cx,
                        provider_name="w3c_gc_drop",
                        proc_name="w3c.gc_drop_pipe",
                        line_name="w3c.gc_drop_line",
                        source_bytes=src_drop,
                    ),
                    because="Open proposal to withdraw and sweep",
                ),
            )
        assert prop_keep.proposal is not None and prop_drop.proposal is not None

        instance = get_playbill_manager().get(instance_id)

        # Finding #6: prove digest-indexed lookup NEVER performs a full accepted-tree scan!
        def _forbid_full_tree(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("protected_provider_cas_digests must not scan full accepted tree")

        with monkeypatch.context() as idx_patch:
            idx_patch.setattr(instance, "immutable_tree_at", _forbid_full_tree)
            protected = protected_provider_cas_digests(
                instance, candidate_digests=(digest_keep, digest_drop)
            )
            assert protected is not None
            assert digest_keep in protected
            assert digest_drop in protected

        # Withdraw prop_drop -> its unreferenced code blob is swept immediately!
        playbill_api.playbill_withdraw_proposal(
            instance_id, prop_drop.proposal.proposal_id, reason="no longer needed"
        )
        assert instance.body_store().availability(digest_drop) == "missing"
        assert instance.body_store().availability(digest_keep) == "present"

        # Finding #6: serialized final retention recheck protects concurrently staged blob!
        from cruxible_core.providers.cas_code import sweep_unreferenced_proposal_code_blobs

        src_race = b"def reduce_tickets(feed):\n    return [{'id': 'r1', 'status': 'open'}]\n"
        digest_race = _sha256(src_race)
        cx._client.store_body(instance_id, src_race)

        def _concurrently_stage_race_proposal() -> None:
            with request_permission_scope(PermissionMode.GOVERNED_WRITE):
                raced = playbill_api.playbill_write(
                    instance_id,
                    request=WriteRequest(
                        definitions=_build_cas_python_bundle(
                            cx,
                            provider_name="w3c_gc_race",
                            proc_name="w3c.gc_race_pipe",
                            line_name="w3c.gc_race_line",
                            source_bytes=src_race,
                        ),
                        because="Concurrently staged proposal reusing digest_race",
                    ),
                )
            assert raced.status == "awaiting_approval"

        erased = sweep_unreferenced_proposal_code_blobs(
            instance,
            candidate_digests=(digest_race,),
            _before_final_recheck=_concurrently_stage_race_proposal,
        )
        assert erased == ()
        assert instance.body_store().availability(digest_race) == "present"

        # Activate prop_keep under ADMIN -> accepted provider blob stays protected!
        with request_permission_scope(PermissionMode.ADMIN):
            playbill_api.playbill_activate(instance_id, prop_keep.proposal.proposal_id)
        with monkeypatch.context() as idx_patch2:
            idx_patch2.setattr(instance, "immutable_tree_at", _forbid_full_tree)
            protected_after = protected_provider_cas_digests(
                instance, candidate_digests=(digest_keep,)
            )
        assert protected_after is not None
        assert digest_keep in protected_after
        assert instance.body_store().availability(digest_keep) == "present"
    finally:
        gen.close()


def test_compiler_rev78_refuses_provider_code_until_upgraded_to_rev79(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compiler Revision 78 refuses ProviderCodeInput until upgraded to Revision 79."""
    with monkeypatch.context() as init_patch:
        init_patch.setattr(
            "cruxible_core.runtime.instance.current_compiler_coordinate",
            lambda: COMPILER_REVISION_78,
        )
        gen = _fresh_playbill_http(
            tmp_path / "server",
            monkeypatch,
            require_independent_approval=False,
        )
        test_client, instance_id, _reviewer_key = next(gen)
    try:
        transport = CruxibleClient(base_url="http://testserver")
        transport._client._client = test_client  # noqa: SLF001
        cx = Cruxible._from_client(transport, instance_id=instance_id, workspace=tmp_path / "ws")  # noqa: SLF001
        with cx.tx(because="Seed schema at rev 78") as seed:
            seed.add_definitions(
                CaptureContractInput(
                    kind="capture_contract",
                    capture_contract=CaptureContractInputRecord(
                        name="w3c.feed_raw",
                        shape="http_response",
                        grade="observed",
                    ),
                )
            )
            seed.schema(W3CTicket)

        src = b"def reduce_tickets(feed):\n    return [{'id': 'r1', 'status': 'open'}]\n"
        cx._client.store_body(instance_id, src)

        refused = playbill_api.playbill_write(
            instance_id,
            request=WriteRequest(
                definitions=_build_cas_python_bundle(
                    cx,
                    provider_name="w3c_rev78_prov",
                    proc_name="w3c.rev78_pipe",
                    line_name="w3c.rev78_line",
                    source_bytes=src,
                ),
                because="Attempt cas_python at rev 78",
            ),
        )
        assert refused.status == "refused", refused
        assert refused.refusal is not None
        assert "provider_code_requires_compiler_upgrade" in refused.refusal.code

        # Upgrade rev 78 -> rev 79 (requires 1 signed approval) and retry -> succeeds!
        upgrade = playbill_api.playbill_propose_compiler_upgrade(
            instance_id,
            target=CURRENT_COMPILER,
            dry_run=False,
        )
        assert upgrade.proposal is not None
        upgrade_proposal_id = (
            upgrade.proposal["admission"]["proposal_id"]
            if isinstance(upgrade.proposal, dict)
            else upgrade.proposal.admission.proposal_id
        )
        from tests.test_server.test_playbill_sdk_demo_world import _approve_and_activate

        _approve_and_activate(test_client, instance_id, _reviewer_key, upgrade_proposal_id)

        accepted = playbill_api.playbill_write(
            instance_id,
            request=WriteRequest(
                definitions=_build_cas_python_bundle(
                    cx,
                    provider_name="w3c_rev78_prov",
                    proc_name="w3c.rev78_pipe",
                    line_name="w3c.rev78_line",
                    source_bytes=src,
                ),
                because="Stage cas_python after upgrading to rev 79",
            ),
        )
        assert accepted.status == "accepted", accepted
    finally:
        gen.close()


def test_cas_wheel_atomic_activation_rolls_back_on_batch_failure_and_lost_cas(
    publisher: tuple[Any, Any, str, Any, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #2: mid-batch provider failure and lost_cas leave ZERO orphaned registrations."""
    from packaging.utils import parse_wheel_filename

    from cruxible_core.providers import cas_code as _cas_code_mod
    from cruxible_core.providers.cas_code import staged_provider_activation
    from cruxible_core.runtime.provider_runtime import PROVIDER_RUNTIME_CONFIG_PATH

    _http, client, instance_id, _reviewer, runtime_wheel = publisher
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True)
    host_api.attach_workspace(instance_id, str(workspace))
    operator = get_playbill_manager().provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(workspace.resolve()),)}),
    )
    (workspace / "feed.json").write_text(json.dumps({"id": "w-rb", "status": "open"}))

    cx = Cruxible._from_client(client, instance_id=instance_id, workspace=workspace)  # noqa: SLF001
    with cx.tx(because="Seed W3CTicket schema and feed contract for rollback test") as seed:
        seed.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="w3c.wheel_feed",
                    shape="http_response",
                    grade="observed",
                ),
            )
        )
        seed.schema(W3CTicket)

    source_bytes = (
        b"import json\ndef reduce_wheel(feed):\n    return [{'id': 'w-rb', 'status': 'open'}]\n"
    )
    pipe = cx.pipeline(
        "w3c.rollback_pipe",
        inputs=cx.file_input(
            "feed",
            path="feed.json",
            capture_contract="w3c.wheel_feed",
            logical_source="w3c.wheel_src",
        ),
        outputs=W3CTicket.emit(cx, role="observation"),
        fn=lambda feed: [],
    )
    _proc_name, full_defs = compile_pipeline_definitions(
        cx,
        pipe,
        bindings={"reduce": "w3c-rb-prov#reduce"},
        line_name="w3c.rollback_line",
        mandate="settle",
        expires="P14D",
    )
    built_wheel, lock_path = _build_schema3_pipeline_wheel(
        cx=cx,
        pipe=pipe,
        compiled_defs=list(full_defs),
        provider_name="w3c-rb-prov",
        version="0.1.0",
        source_bytes=source_bytes,
        function_name="reduce_wheel",
        runtime_wheel=runtime_wheel,
        work_dir=tmp_path / "rb_wheel_build",
    )
    wheel_bytes = built_wheel.read_bytes()
    wheel_digest = _sha256(wheel_bytes)
    lock_bytes = lock_path.read_bytes()
    lock_digest = _sha256(lock_bytes)
    runtime_bytes = runtime_wheel.read_bytes()
    runtime_digest = _sha256(runtime_bytes)

    client.store_body(instance_id, wheel_bytes)
    client.store_body(instance_id, lock_bytes)
    client.store_body(instance_id, runtime_bytes)
    client.store_body(instance_id, source_bytes)

    rt_name, rt_version, _rt_build, _rt_tags = parse_wheel_filename(runtime_wheel.name)
    provider_code_def = ProviderCodeInput(
        kind="provider_code",
        provider_name="w3c-rb-prov",
        artifact_kind="cas_wheel",
        source_digest=wheel_digest,
        filename=built_wheel.name,
        lock_digest=lock_digest,
        dependency_wheels=(
            ProviderCasWheelDependencyPin(
                name=str(rt_name),
                version=str(rt_version),
                filename=runtime_wheel.name,
                sha256=runtime_digest,
            ),
        ),
        offline=False,
        source_sha256=_sha256(source_bytes),
    )

    with request_permission_scope(PermissionMode.GOVERNED_WRITE):
        proposed = playbill_api.playbill_write(
            instance_id,
            request=WriteRequest(
                definitions=[*full_defs, provider_code_def],
                because="Propose cas_wheel for atomic rollback verification",
            ),
        )
    assert proposed.status == "awaiting_approval"
    assert proposed.proposal is not None
    proposal_id = proposed.proposal.proposal_id

    deployments_before = set(operator.deployments.keys())
    runtime_cfg_path = operator.state_root / PROVIDER_RUNTIME_CONFIG_PATH
    persisted_before = (
        {
            d["deployment_digest"]
            for d in json.loads(runtime_cfg_path.read_text(encoding="utf-8")).get("deployments", [])
        }
        if runtime_cfg_path.is_file()
        else set()
    )

    # Case A: simulated lost_cas during settle_and_activate MUST roll back the new registration!
    instance = get_playbill_manager().get(instance_id)
    orig_settle = instance.settle_and_activate

    def _simulate_lost_cas(*args: Any, **kwargs: Any) -> Any:
        # Prove the deployment WAS registered right before settlement (atomicity precondition).
        assert set(operator.deployments.keys()) > deployments_before
        from types import SimpleNamespace

        return SimpleNamespace(status="lost_cas", accepted=None)

    with monkeypatch.context() as lost_cas_patch:
        lost_cas_patch.setattr(instance, "settle_and_activate", _simulate_lost_cas)
        with request_permission_scope(PermissionMode.ADMIN):
            lost = playbill_api.playbill_activate(instance_id, proposal_id)
        assert lost.status == "lost_cas"

    # Verify ZERO orphaned registrations remain in memory OR persisted provider-runtime.json!
    assert set(operator.deployments.keys()) == deployments_before
    persisted_after_lost = (
        {
            d["deployment_digest"]
            for d in json.loads(runtime_cfg_path.read_text(encoding="utf-8")).get("deployments", [])
        }
        if runtime_cfg_path.is_file()
        else set()
    )
    assert persisted_after_lost == persisted_before
    assert orig_settle is not None

    # Case B: mid-batch failure on provider #2 of 2 leaves ZERO registrations from provider #1!
    ev = instance.proposal_evidence()
    evaluation = ev.read_evaluation(proposal_id)
    assert evaluation.evaluated_tree_oid is not None
    assert evaluation.candidate_digest is not None
    candidate = ev.read_candidate(evaluation.candidate_digest)
    prov_paths = [
        m.path
        for m in candidate.members
        if m.path.startswith("providers/") and m.path.endswith(".json")
    ]
    assert len(prov_paths) == 1
    first_path = prov_paths[0]
    first_raw = instance.proposal_blobs(
        evaluation.evaluated_tree_oid, (first_path,), proposal_id=proposal_id
    )[first_path]
    second_path = "providers/w3c-rb-second/failing.json"
    fake_tree = {first_path: first_raw, second_path: first_raw}

    real_prepare = _cas_code_mod.prepare_cas_wheel_deployment
    calls = 0

    def _fail_second_member(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("simulated second-provider preparation failure")
        return real_prepare(*args, **kwargs)

    with monkeypatch.context() as batch_patch:
        batch_patch.setattr(_cas_code_mod, "prepare_cas_wheel_deployment", _fail_second_member)
        # Stub candidate_executable_provider_changes to return 2 wheel providers.
        from cruxible_client.contracts.providers import parse_provider

        prov_obj = parse_provider(first_raw, path=first_path)
        batch_patch.setattr(
            _cas_code_mod,
            "candidate_executable_provider_changes",
            lambda *_a, **_k: ((first_path, prov_obj), (second_path, prov_obj)),
        )
        with pytest.raises(RuntimeError, match="simulated second-provider preparation failure"):
            with staged_provider_activation(
                instance,
                operator=operator,
                candidate_tree=fake_tree,
                parent_tree={},
                member_paths=(first_path, second_path),
            ):
                pass
    assert calls == 2
    assert set(operator.deployments.keys()) == deployments_before
    persisted_after_batch = (
        {
            d["deployment_digest"]
            for d in json.loads(runtime_cfg_path.read_text(encoding="utf-8")).get("deployments", [])
        }
        if runtime_cfg_path.is_file()
        else set()
    )
    assert persisted_after_batch == persisted_before


def test_warm_review_cache_zero_candidate_reads_and_newline_preserving_source_diffs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #10: warm review pages skip candidate/blob reads; diffs preserve newlines/CRLF."""
    from cruxible_core.providers.cas_code import _render_source_unified_diff
    from cruxible_core.service.proposals.review import service_review_playbill_proposal
    from cruxible_core.storage.cas import BodyAccessContext

    # 1. Newline and CRLF vs LF differences NEVER collapse to "(identical source bytes)".
    no_nl = "def reduce_tickets(feed):\n    return []"
    with_nl = "def reduce_tickets(feed):\n    return []\n"
    crlf = "def reduce_tickets(feed):\r\n    return []\r\n"

    diff_trailing = _render_source_unified_diff(no_nl, with_nl, fromfile="a/r.py", tofile="b/r.py")
    assert diff_trailing != "(identical source bytes)"
    assert "\\ No newline at end of file" in diff_trailing
    assert "-    return []" in diff_trailing
    assert "+    return []" in diff_trailing

    diff_crlf = _render_source_unified_diff(crlf, with_nl, fromfile="a/r.py", tofile="b/r.py")
    assert diff_crlf != "(identical source bytes)"
    assert "\\r" in diff_crlf

    diff_same = _render_source_unified_diff(with_nl, with_nl, fromfile="a/r.py", tofile="b/r.py")
    assert diff_same == "(identical source bytes)"

    # 2. Warm review pages (both with and without Providers) perform ZERO candidate/blob reads!
    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer_key = next(gen)
    try:
        transport = CruxibleClient(base_url="http://testserver")
        transport._client._client = test_client  # noqa: SLF001
        cx = Cruxible._from_client(transport, instance_id=instance_id, workspace=tmp_path / "ws")  # noqa: SLF001
        with cx.tx(because="Seed schema for warm review cache test") as seed:
            seed.add_definitions(
                CaptureContractInput(
                    kind="capture_contract",
                    capture_contract=CaptureContractInputRecord(
                        name="w3c.feed_raw",
                        shape="http_response",
                        grade="observed",
                    ),
                )
            )
            seed.schema(W3CTicket)

        src = no_nl.encode("utf-8")
        cx._client.store_body(instance_id, src)
        with request_permission_scope(PermissionMode.GOVERNED_WRITE):
            prop = playbill_api.playbill_write(
                instance_id,
                request=WriteRequest(
                    definitions=_build_cas_python_bundle(
                        cx,
                        provider_name="w3c_warm_prov",
                        proc_name="w3c.warm_pipe",
                        line_name="w3c.warm_line",
                        source_bytes=src,
                    ),
                    because="Stage provider for warm review cache test",
                ),
            )
        assert prop.proposal is not None
        proposal_id = prop.proposal.proposal_id
        instance = get_playbill_manager().get(instance_id)

        # Cold review builds the summary cache once.
        cold = service_review_playbill_proposal(
            instance,
            proposal_id=proposal_id,
            detail=False,
            access=BodyAccessContext(principal_id="reviewer", can_read_body=True),
        )
        assert cold.requires_admin is True
        assert len(cold.code_diffs) == 1
        assert cold.code_diffs[0].diff is not None
        assert "\\ No newline at end of file" in cold.code_diffs[0].diff

        # Warm review MUST NOT call read_candidate, proposal_blobs, or blobs_at!
        with monkeypatch.context() as warm_patch:
            warm_patch.setattr(
                type(instance.proposal_evidence()),
                "read_candidate",
                lambda *_a, **_k: pytest.fail("warm review must not read_candidate"),
            )
            warm_patch.setattr(
                instance,
                "proposal_blobs",
                lambda *_a, **_k: pytest.fail("warm review must not call proposal_blobs"),
            )
            warm_patch.setattr(
                instance,
                "blobs_at",
                lambda *_a, **_k: pytest.fail("warm review must not call blobs_at"),
            )
            warm = service_review_playbill_proposal(
                instance,
                proposal_id=proposal_id,
                detail=False,
                access=BodyAccessContext(principal_id="reviewer", can_read_body=True),
            )
            assert warm.requires_admin is True
            assert warm.code_diffs == cold.code_diffs

            # Warm review with can_read_body=False still avoids reads and redacts diff text!
            warm_redacted = service_review_playbill_proposal(
                instance,
                proposal_id=proposal_id,
                detail=False,
                access=BodyAccessContext(principal_id="reader", can_read_body=False),
            )
            assert warm_redacted.requires_admin is True
            assert len(warm_redacted.code_diffs) == 1
            assert warm_redacted.code_diffs[0].diff is None
    finally:
        gen.close()


def test_staged_activation_rollback_preserves_concurrent_reuse_and_post_main_advance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 High #1: rollback never unregisters concurrently claimed/committed or accepted deps."""
    from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle
    from cruxible_client.contracts.provider_registration import (
        DeclaredOperation,
        OperationSource,
        ProviderDeclares,
    )
    from cruxible_client.contracts.providers import (
        NamedProviderBuild,
        ProviderCasWheelPin,
        ProviderDistributionRef,
        ProviderImplementationManifest,
        ProviderRuntimeArtifactPayload,
        ProviderRuntimeManifest,
        cas_wheel_environment_pin_key,
        provider_build_key,
        provider_expected_implementation_records,
        provider_manifest_digest,
        provider_path,
        render_provider,
    )
    from cruxible_client.contracts.shapes import Contract, ContractField, StringType
    from cruxible_core.providers import cas_code
    from cruxible_core.providers.cas_code import staged_provider_activation
    from cruxible_core.providers.provider_local_runtime import LocalProviderDeploymentV1
    from cruxible_core.runtime.provider_runtime import (
        ProviderDeploymentConfigV1,
        ProviderRuntimeOperator,
    )

    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer = next(gen)
    try:
        instance = get_playbill_manager().get(instance_id)
        operator = ProviderRuntimeOperator(tmp_path / "op_state")

        wheel_bytes = b"synthetic-wheel-archive-for-rollback-concurrency-test"
        wheel_sha = _sha256(wheel_bytes)
        manifest = ProviderRuntimeManifest(
            schema_version=2,
            provider_id="w3c.r2.concurrent",
            distribution=ProviderDistributionRef(name="w3c-r2-concurrent", version="0.1.0"),
            supported_protocol_majors=(1,),
            implementations=(
                ProviderImplementationManifest(
                    entrypoint="w3c_r2_concurrent.provider:reduce",
                    backends=("local_env",),
                    deterministic=True,
                ),
            ),
        )
        dist = ProviderCasWheelPin(
            name="w3c-r2-concurrent",
            version="0.1.0",
            filename="w3c_r2_concurrent-0.1.0-py3-none-any.whl",
            sha256=wheel_sha,
        )
        runtime_artifact = ProviderRuntimeArtifactPayload(
            provider_id="w3c.r2.concurrent",
            manifest=manifest,
            manifest_digest=provider_manifest_digest(manifest),
            distribution=dist,
        )
        bkey = provider_build_key(runtime_artifact).value
        in_c = Contract(name="demo.in", version=1, fields={"x": ContractField(type=StringType())})
        out_c = Contract(name="demo.out", version=1, fields={"y": ContractField(type=StringType())})
        provider = NamedProviderBuild(
            artifact_format="cruxible-provider-v8",
            identity=ArtifactIdentity(kind="Provider", name=f"w3c.r2.concurrent/{bkey}"),
            lifecycle=ArtifactLifecycle(state="live"),
            control_domain="customer",
            operations=(
                DeclaredOperation.model_validate(
                    {
                        "name": "reduce",
                        "description": "Reduce feed.",
                        "source": OperationSource(path="pkg/provider.py").model_dump(mode="json"),
                        "serves": ["demo.cap"],
                        "in": "demo.in@1",
                        "out": "demo.out@1",
                        "effect": "pure",
                        "entrypoint": "w3c_r2_concurrent.provider:reduce",
                    }
                ),
            ),
            declares=ProviderDeclares(contracts=(in_c, out_c)),
            signing_keys=(),
            implementations=provider_expected_implementation_records(runtime_artifact),
            runtime_artifact=runtime_artifact,
            source_digest=wheel_sha,
        )
        prov_path = provider_path(provider.identity.name)
        prov_raw = render_provider(provider)
        pin_key = cas_wheel_environment_pin_key((), dist=dist)
        dep_digest = "sha256:" + "a" * 64

        # Create dummy relative paths inside operator.state_root so _deployment() succeeds.
        for rel in ("wheels/w.whl", "locks/uv.lock", "envs/e/manifest.json", "envs/e/bin/python"):
            p = operator.state_root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"x")
        cfg_entry = ProviderDeploymentConfigV1(
            deployment_digest=dep_digest,
            distribution_path="wheels/w.whl",
            lock_path="locks/uv.lock",
            environment_path="envs/e",
            environment_manifest_path="envs/e/manifest.json",
            environment_pin_key=pin_key,
            interpreter_path="envs/e/bin/python",
            provider_runtime_version="0.7.0",
        )
        verified_dep = LocalProviderDeploymentV1(
            deployment_digest=dep_digest,
            distribution_path=operator.state_root / "wheels/w.whl",
            lock_path=operator.state_root / "locks/uv.lock",
            environment_path=operator.state_root / "envs/e",
            environment_manifest_path=operator.state_root / "envs/e/manifest.json",
            environment_pin_key=pin_key,
            interpreter_path=operator.state_root / "envs/e/bin/python",
            provider_runtime_version="0.7.0",
        )
        monkeypatch.setattr(
            cas_code,
            "prepare_cas_wheel_deployment",
            lambda *_a, **_k: (cfg_entry, verified_dep),
        )

        # (a1) A registers D -> B reuses D and commits -> A rolls back -> D MUST stay registered!
        cm_a = staged_provider_activation(
            instance,
            operator=operator,
            candidate_tree={prov_path: prov_raw},
            parent_tree={},
            member_paths=(prov_path,),
        )
        handle_a = cm_a.__enter__()
        assert handle_a.registered_digests == (dep_digest,)
        assert dep_digest in operator.deployments

        with staged_provider_activation(
            instance,
            operator=operator,
            candidate_tree={prov_path: prov_raw},
            parent_tree={},
            member_paths=(prov_path,),
        ) as handle_b:
            assert handle_b.registered_digests == ()
            handle_b.mark_accepted()

        # A loses settlement (no mark_accepted) and exits: D MUST stay registered!
        cm_a.__exit__(None, None, None)
        assert dep_digest in operator.deployments
        assert any(d.deployment_digest == dep_digest for d in operator._load_config().deployments)  # noqa: SLF001

        # Clean up D to test inverse interleaving and (b) post-main-advance exception.
        operator.unregister_deployments((dep_digest,))
        assert dep_digest not in operator.deployments

        # (a2) A registers D -> B claims D -> A rolls back while B still active -> D stays ->
        # B also rolls back -> NOW D is cleanly unregistered!
        cm_a2 = staged_provider_activation(
            instance,
            operator=operator,
            candidate_tree={prov_path: prov_raw},
            parent_tree={},
            member_paths=(prov_path,),
        )
        cm_a2.__enter__()
        cm_b2 = staged_provider_activation(
            instance,
            operator=operator,
            candidate_tree={prov_path: prov_raw},
            parent_tree={},
            member_paths=(prov_path,),
        )
        cm_b2.__enter__()
        cm_a2.__exit__(None, None, None)
        assert dep_digest in operator.deployments
        cm_b2.__exit__(None, None, None)
        assert dep_digest not in operator.deployments
        assert not any(
            d.deployment_digest == dep_digest
            for d in operator._load_config().deployments  # noqa: SLF001
        )

        # (b) Post-main-advance exception: main already contains prov_path == prov_raw when an
        # exception unwinds staged_provider_activation before mark_accepted() runs -> D MUST stay!
        with monkeypatch.context() as main_patch:
            main_patch.setattr(
                instance,
                "blob_at",
                lambda _oid, p: prov_raw if p == prov_path else None,
            )
            with pytest.raises(RuntimeError, match="post-CAS publication failure"):
                with staged_provider_activation(
                    instance,
                    operator=operator,
                    candidate_tree={prov_path: prov_raw},
                    parent_tree={},
                    member_paths=(prov_path,),
                ):
                    # Simulates main already advancing before a post-CAS exception raises
                    # (mark_accepted() is never reached!).
                    raise RuntimeError("post-CAS publication failure")
        assert dep_digest in operator.deployments
        assert any(d.deployment_digest == dep_digest for d in operator._load_config().deployments)  # noqa: SLF001
    finally:
        gen.close()


def test_accepted_provider_cas_index_atomic_and_monotonic_across_heads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 High #4a: older-coordinate reads never rewind the monotonic head index."""
    from cruxible_core.providers.cas_code import (
        _ACCEPTED_PROVIDER_CAS_INDEXES,
        accepted_provider_paths_for_cas_digests,
    )

    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer_key = next(gen)
    try:
        transport = CruxibleClient(base_url="http://testserver")
        transport._client._client = test_client  # noqa: SLF001
        cx = Cruxible._from_client(transport, instance_id=instance_id, workspace=tmp_path / "ws")  # noqa: SLF001
        with cx.tx(because="Seed schema for monotonic CAS index test") as seed:
            seed.add_definitions(
                CaptureContractInput(
                    kind="capture_contract",
                    capture_contract=CaptureContractInputRecord(
                        name="w3c.feed_raw",
                        shape="http_response",
                        grade="observed",
                    ),
                )
            )
            seed.schema(W3CTicket)

        src1 = b"def reduce_tickets(feed):\n    return [{'id': 'm1', 'status': 'open'}]\n"
        src2 = b"def reduce_tickets(feed):\n    return [{'id': 'm2', 'status': 'closed'}]\n"
        d1 = _sha256(src1)
        d2 = _sha256(src2)
        cx._client.store_body(instance_id, src1)
        cx._client.store_body(instance_id, src2)

        with request_permission_scope(PermissionMode.ADMIN):
            r1 = playbill_api.playbill_write(
                instance_id,
                request=WriteRequest(
                    definitions=_build_cas_python_bundle(
                        cx,
                        provider_name="w3c_mono_one",
                        proc_name="w3c.mono_one_pipe",
                        line_name="w3c.mono_one_line",
                        source_bytes=src1,
                    ),
                    because="Accept provider 1",
                ),
            )
        assert r1.status == "accepted"
        instance = get_playbill_manager().get(instance_id)
        head1 = instance.accepted_coordinate()

        with request_permission_scope(PermissionMode.ADMIN):
            r2 = playbill_api.playbill_write(
                instance_id,
                request=WriteRequest(
                    definitions=_build_cas_python_bundle(
                        cx,
                        provider_name="w3c_mono_two",
                        proc_name="w3c.mono_two_pipe",
                        line_name="w3c.mono_two_line",
                        source_bytes=src2,
                    ),
                    because="Accept provider 2",
                ),
            )
        assert r2.status == "accepted"
        head2 = instance.accepted_coordinate()
        assert head2.git_oid != head1.git_oid

        # Warm index at head2: sees both d1 and d2.
        at_head2 = accepted_provider_paths_for_cas_digests(instance, head2, (d1, d2))
        assert set(at_head2) == {d1, d2}
        cached_index = _ACCEPTED_PROVIDER_CAS_INDEXES[instance]
        head2_tree_oid = cached_index.providers_tree_oid
        head2_gen = cached_index.head_generation
        assert head2_gen is not None

        # Interleaved older-coordinate read at head1 returns only d1 and MUST NOT rewind index.
        at_head1 = accepted_provider_paths_for_cas_digests(instance, head1, (d1, d2))
        assert set(at_head1) == {d1}
        assert cached_index.providers_tree_oid == head2_tree_oid
        assert cached_index.head_generation == head2_gen

        # Subsequent head2 read hits the un-rewound index in O(1) with ZERO blob re-reads.
        def _forbid_blob_read(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("head2 cache hit must not re-read blobs after head1 query")

        with monkeypatch.context() as patch:
            patch.setattr(instance._ledger, "read_blob", _forbid_blob_read)  # noqa: SLF001
            at_head2_again = accepted_provider_paths_for_cas_digests(instance, head2, (d1, d2))
        assert set(at_head2_again) == {d1, d2}
    finally:
        gen.close()


def test_withdrawing_provider_proposal_preserves_open_document_shared_cas_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 High #4b: withdrawing a Provider proposal keeps shared CAS bytes for open Docs/Sources."""
    from cruxible_client.contracts.authoring.inputs import SourceInput
    from cruxible_client.contracts.documents import DocumentLifecycle, DocumentShell
    from cruxible_client.contracts.sources import SnapshotSourceSpec
    from cruxible_core.providers.cas_code import sweep_unreferenced_proposal_code_blobs

    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer_key = next(gen)
    try:
        transport = CruxibleClient(base_url="http://testserver")
        transport._client._client = test_client  # noqa: SLF001
        cx = Cruxible._from_client(transport, instance_id=instance_id, workspace=tmp_path / "ws")  # noqa: SLF001
        with cx.tx(because="Seed schema for shared CAS body test") as seed:
            seed.add_definitions(
                CaptureContractInput(
                    kind="capture_contract",
                    capture_contract=CaptureContractInputRecord(
                        name="w3c.feed_raw",
                        shape="http_response",
                        grade="observed",
                    ),
                )
            )
            seed.schema(W3CTicket)

        # Shared bytes valid as both UTF-8 Document/Snapshot body AND stdlib Python reducer!
        shared_doc_bytes = (
            b"def reduce_tickets(feed):\n    return [{'id': 'doc1', 'status': 'open'}]\n"
        )
        shared_doc_digest = _sha256(shared_doc_bytes)
        cx._client.store_body(instance_id, shared_doc_bytes)

        shared_snap_bytes = (
            b"def reduce_tickets(feed):\n    return [{'id': 'snap1', 'status': 'closed'}]\n"
        )
        shared_snap_digest = _sha256(shared_snap_bytes)
        cx._client.store_body(instance_id, shared_snap_bytes)

        # 1. Open Document proposal & open Snapshot Source proposal holding shared CAS bodies.
        with request_permission_scope(PermissionMode.GOVERNED_WRITE):
            doc_prop = playbill_api.playbill_propose_document(
                instance_id,
                shell=DocumentShell(
                    identity="document:shared-doc",
                    document_kind="note",
                    title="Shared Body Doc",
                    media_type="text/plain",
                    body_digest=shared_doc_digest,
                    governance_scope=("default",),
                    lifecycle=DocumentLifecycle(revision=1),
                ),
                proposal_name="shared-doc-proposal",
                accept="never",
            )
            snap_prop = playbill_api.playbill_write(
                instance_id,
                request=WriteRequest(
                    definitions=(
                        SourceInput(
                            kind="source",
                            source_id="shared-snap",
                            spec=SnapshotSourceSpec(
                                body_digest=shared_snap_digest,
                                byte_length=len(shared_snap_bytes),
                                label="shared.py",
                            ),
                        ),
                    ),
                    because="Open Snapshot Source proposal holding shared CAS body",
                    accept="never",
                ),
            )
            prov_doc_prop = playbill_api.playbill_write(
                instance_id,
                request=WriteRequest(
                    definitions=_build_cas_python_bundle(
                        cx,
                        provider_name="w3c_shared_doc_prov",
                        proc_name="w3c.shared_doc_pipe",
                        line_name="w3c.shared_doc_line",
                        source_bytes=shared_doc_bytes,
                    ),
                    because="Provider proposal sharing bytes with open Document proposal",
                    accept="never",
                ),
            )
            prov_snap_prop = playbill_api.playbill_write(
                instance_id,
                request=WriteRequest(
                    definitions=_build_cas_python_bundle(
                        cx,
                        provider_name="w3c_shared_snap_prov",
                        proc_name="w3c.shared_snap_pipe",
                        line_name="w3c.shared_snap_line",
                        source_bytes=shared_snap_bytes,
                    ),
                    because="Provider proposal sharing bytes with open Snapshot Source proposal",
                    accept="never",
                ),
            )
        assert doc_prop.proposal is not None and snap_prop.proposal is not None
        doc_proposal_id = (
            doc_prop.proposal["admission"]["proposal_id"]
            if isinstance(doc_prop.proposal, dict)
            else doc_prop.proposal.admission.proposal_id
        )
        assert prov_doc_prop.proposal is not None and prov_snap_prop.proposal is not None

        instance = get_playbill_manager().get(instance_id)

        # Withdraw both Provider proposals: shared bodies MUST remain present for open Doc & Source!
        playbill_api.playbill_withdraw_proposal(
            instance_id, prov_doc_prop.proposal.proposal_id, reason="withdraw doc-sharing provider"
        )
        playbill_api.playbill_withdraw_proposal(
            instance_id,
            prov_snap_prop.proposal.proposal_id,
            reason="withdraw snap-sharing provider",
        )
        assert instance.body_store().availability(shared_doc_digest) == "present"
        assert instance.body_store().availability(shared_snap_digest) == "present"

        # Now withdraw the Document and Snapshot Source proposals -> sweep erases both cleanly!
        playbill_api.playbill_withdraw_proposal(instance_id, doc_proposal_id, reason="withdraw doc")
        playbill_api.playbill_withdraw_proposal(
            instance_id, snap_prop.proposal.proposal_id, reason="withdraw snap"
        )
        erased = sweep_unreferenced_proposal_code_blobs(
            instance,
            candidate_digests=(shared_doc_digest, shared_snap_digest),
        )
        assert set(erased) == {shared_doc_digest, shared_snap_digest}
        assert instance.body_store().availability(shared_doc_digest) == "missing"
        assert instance.body_store().availability(shared_snap_digest) == "missing"
    finally:
        gen.close()


def test_cas_gc_and_bounded_env_gc_explain_query_plan_zero_scans(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 High #5a: every SQL query in CAS GC and bounded env GC uses SEARCH (zero SCAN)."""
    from cruxible_client.contracts.authoring.inputs import SourceInput
    from cruxible_client.contracts.documents import DocumentLifecycle, DocumentShell
    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_client.contracts.sources import SnapshotSourceSpec
    from cruxible_core.service.proposals.proposals import _bound_inventory

    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer_key = next(gen)
    try:
        transport = CruxibleClient(base_url="http://testserver")
        transport._client._client = test_client  # noqa: SLF001
        cx = Cruxible._from_client(transport, instance_id=instance_id, workspace=tmp_path / "ws")  # noqa: SLF001

        doc_bytes = b"# accepted doc body\n"
        snap_bytes = b"snapshot content\n"
        doc_digest = _sha256(doc_bytes)
        snap_digest = _sha256(snap_bytes)
        cx._client.store_body(instance_id, doc_bytes)
        cx._client.store_body(instance_id, snap_bytes)

        with request_permission_scope(PermissionMode.ADMIN):
            playbill_api.playbill_propose_document(
                instance_id,
                shell=DocumentShell(
                    identity="document:eqp-doc",
                    document_kind="note",
                    title="EQP Doc",
                    media_type="text/markdown",
                    body_digest=doc_digest,
                    governance_scope=("default",),
                    lifecycle=DocumentLifecycle(revision=1),
                ),
                proposal_name="eqp-doc-proposal",
                accept="if_allowed",
            )
            playbill_api.playbill_write(
                instance_id,
                request=WriteRequest(
                    definitions=(
                        CaptureContractInput(
                            kind="capture_contract",
                            capture_contract=CaptureContractInputRecord(
                                name="w3c.feed_raw",
                                shape="http_response",
                                grade="observed",
                            ),
                        ),
                        SourceInput(
                            kind="source",
                            source_id="eqp-snap",
                            spec=SnapshotSourceSpec(
                                body_digest=snap_digest,
                                byte_length=len(snap_bytes),
                                label="eqp.txt",
                            ),
                        ),
                    ),
                    because="Seed accepted snapshot source for EXPLAIN QUERY PLAN",
                ),
            )
        with cx.tx(because="Seed ticket schema") as seed:
            seed.schema(W3CTicket)

        src = b"def reduce_tickets(feed):\n    return [{'id': 'e1', 'status': 'open'}]\n"
        src_digest = _sha256(src)
        cx._client.store_body(instance_id, src)
        with request_permission_scope(PermissionMode.ADMIN):
            playbill_api.playbill_write(
                instance_id,
                request=WriteRequest(
                    definitions=_build_cas_python_bundle(
                        cx,
                        provider_name="w3c_eqp_prov",
                        proc_name="w3c.eqp_pipe",
                        line_name="w3c.eqp_line",
                        source_bytes=src,
                    ),
                    because="Accept CAS provider for EXPLAIN QUERY PLAN",
                ),
            )

        instance = get_playbill_manager().get(instance_id)
        head = instance.accepted_coordinate()
        probe_d = "sha256:" + "a" * 64
        probe_id = "Provider:w3c_eqp_prov/" + "b" * 64

        def _check_plan(conn: Any, label: str, sql: str, params: tuple[Any, ...]) -> list[str]:
            rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
            details = [str(row[-1]) for row in rows]
            for detail in details:
                assert not detail.startswith("SCAN "), (
                    f"{label} produced table/index SCAN: {details}"
                )
                assert " SCAN " not in detail, f"{label} produced table/index SCAN: {details}"
            return details

        plans: dict[str, list[str]] = {}
        with instance.bind_accepted_projection(head) as projection:
            typed_conn = projection.typed.connection
            cit_conn = projection.citations.connection
            plans["documents_body"] = _check_plan(
                typed_conn,
                "documents_body",
                "SELECT body_digest FROM main.documents WHERE body_digest IN (?,?)",
                (doc_digest, probe_d),
            )
            plans["sources_snapshot"] = _check_plan(
                typed_conn,
                "sources_snapshot",
                "SELECT snapshot_digest FROM main.sources "
                "WHERE source_class='snapshot' AND snapshot_digest=? LIMIT 1",
                (snap_digest,),
            )
            assert any(
                "_mvcc_sources_by_snapshot_digest" in d for d in plans["sources_snapshot"]
            ), plans["sources_snapshot"]
            plans["captures_pk"] = _check_plan(
                cit_conn,
                "captures_pk",
                "SELECT capture_digest FROM captures WHERE capture_digest IN (?,?)",
                (probe_d, src_digest),
            )
            plans["citation_uses_capture"] = _check_plan(
                cit_conn,
                "citation_uses_capture",
                "SELECT capture_digest FROM citation_uses WHERE capture_digest IN (?,?)",
                (probe_d, src_digest),
            )
            plans["captures_commitment"] = _check_plan(
                cit_conn,
                "captures_commitment",
                "SELECT evidence_commitment_digest FROM captures "
                "WHERE evidence_commitment_digest IN (?,?)",
                (probe_d, src_digest),
            )
            plans["captures_observed"] = _check_plan(
                cit_conn,
                "captures_observed",
                "SELECT observed_content_digest FROM captures "
                "WHERE observed_content_digest IN (?,?)",
                (probe_d, src_digest),
            )
            plans["env_gc_providers_head_or_pin"] = _check_plan(
                typed_conn,
                "env_gc_providers_head_or_pin",
                "SELECT p.path FROM main.providers p "
                "WHERE p.identity IN (?) AND ("
                " EXISTS (SELECT 1 FROM main.provider_heads h "
                "  WHERE h.provider_name=p.provider_name "
                "  AND h.identity=p.identity AND p.lifecycle='live') "
                " OR EXISTS (SELECT 1 FROM main.provider_pinners pin "
                "  WHERE pin.target_identity=p.identity)"
                ")",
                (probe_id,),
            )
            plans["env_gc_providers_ambiguous"] = _check_plan(
                typed_conn,
                "env_gc_providers_ambiguous",
                "SELECT DISTINCT p.provider_name FROM main.providers p "
                "JOIN main.provider_heads h ON h.provider_name=p.provider_name "
                "WHERE p.identity IN (?) AND h.ambiguous=1",
                (probe_id,),
            )

        with _bound_inventory(instance, AcceptedCoordinate.from_internal(head)) as bound:
            assert bound is not None
            pconn, _seq = bound
            # Partial-index existence check (LIMIT 1 over sparse incomplete-evaluation index).
            partial_rows = pconn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT 1 FROM proposals INDEXED BY proposals_by_incomplete_evaluation "
                "WHERE (evaluation_status='missing' "
                "OR (evaluation_status='candidate' AND admission_path IS NULL)) "
                "AND withdrawal_path IS NULL LIMIT 1"
            ).fetchall()
            partial_details = [str(row[-1]) for row in partial_rows]
            assert any("proposals_by_incomplete_evaluation" in d for d in partial_details), (
                partial_details
            )
            plans["proposals_incomplete_eval"] = partial_details
            plans["proposals_incomplete_refs"] = _check_plan(
                pconn,
                "proposals_incomplete_refs",
                "SELECT 1 FROM proposal_provider_refs WHERE ref_kind='incomplete' LIMIT 1",
                (),
            )
            plans["proposals_cas_refs"] = _check_plan(
                pconn,
                "proposals_cas_refs",
                "SELECT DISTINCT r.ref_key "
                "FROM proposal_provider_refs r "
                "JOIN proposals p ON p.proposal_id=r.proposal_id "
                "WHERE r.ref_kind='cas' AND r.ref_key IN (?,?) "
                "AND p.withdrawal_path IS NULL",
                (probe_d, src_digest),
            )
            plans["proposals_cas_provider_refs"] = _check_plan(
                pconn,
                "proposals_cas_provider_refs",
                "SELECT r.proposal_id, p.evaluated_tree_oid, r.provider_path "
                "FROM proposal_provider_refs r "
                "JOIN proposals p ON p.proposal_id=r.proposal_id "
                "WHERE r.ref_kind='cas' AND r.ref_key IN (?,?) "
                "AND r.provider_path LIKE 'providers/%'",
                (probe_d, src_digest),
            )
        assert len(plans) == 12
    finally:
        gen.close()


def test_bounded_cas_and_env_gc_stay_flat_at_two_world_sizes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 High #5b: two-size GC counters prove flat O(candidate) SQL steps and zero dep scans."""
    from cruxible_client.contracts.authoring.inputs import SourceInput
    from cruxible_client.contracts.documents import DocumentLifecycle, DocumentShell
    from cruxible_client.contracts.sources import SnapshotSourceSpec
    from cruxible_client.contracts.write import FileEvidence
    from cruxible_core.providers.provider_local_runtime import (
        ProviderInstallationVerificationV2,
    )
    from cruxible_core.runtime.provider_runtime import (
        ProviderDeploymentConfigV1,
        ProviderRuntimeOperator,
    )
    from cruxible_core.service.procedures.provider_installation import (
        service_gc_provider_custody,
    )
    from tests.test_scale._counters import counting, trace_sqlite

    class _NoFullScanDeployments(dict[str, Any]):
        """Dict wrapper that counts any O(N) whole-dict iteration."""

        def __init__(self, initial: dict[str, Any]) -> None:
            super().__init__(initial)
            self.full_scans = 0

        def values(self) -> Any:
            self.full_scans += 1
            return super().values()

        def items(self) -> Any:
            self.full_scans += 1
            return super().items()

        def __iter__(self) -> Any:
            self.full_scans += 1
            return super().__iter__()

    def _measure_world(world_dir: Path, *, unrelated_count: int) -> dict[str, int]:
        with trace_sqlite(world_dir):
            gen = _fresh_playbill_http(
                world_dir / "server", monkeypatch, require_independent_approval=False
            )
            test_client, instance_id, _reviewer_key = next(gen)
            try:
                transport = CruxibleClient(base_url="http://testserver")
                transport._client._client = test_client  # noqa: SLF001
                ws = world_dir / "ws"
                ws.mkdir(parents=True, exist_ok=True)
                cx = Cruxible._from_client(  # noqa: SLF001
                    transport, instance_id=instance_id, workspace=ws
                )
                defs: list[Any] = [
                    CaptureContractInput(
                        kind="capture_contract",
                        capture_contract=CaptureContractInputRecord(
                            name="w3c.feed_raw",
                            shape="http_response",
                            grade="observed",
                        ),
                    )
                ]
                for idx in range(unrelated_count):
                    snap_body = f"unrelated snapshot body {idx}\n".encode()
                    snap_d = _sha256(snap_body)
                    cx._client.store_body(instance_id, snap_body)
                    defs.append(
                        SourceInput(
                            kind="source",
                            source_id=f"gc-snap-{idx:03d}",
                            spec=SnapshotSourceSpec(
                                body_digest=snap_d,
                                byte_length=len(snap_body),
                                label=f"snap-{idx:03d}.txt",
                            ),
                        )
                    )
                with request_permission_scope(PermissionMode.ADMIN):
                    playbill_api.playbill_write(
                        instance_id,
                        request=WriteRequest(
                            definitions=tuple(defs),
                            because=f"Seed {unrelated_count} unrelated snapshot sources",
                        ),
                    )
                    for idx in range(unrelated_count):
                        doc_body = f"unrelated document body {idx}\n".encode()
                        doc_d = _sha256(doc_body)
                        cx._client.store_body(instance_id, doc_body)
                        playbill_api.playbill_propose_document(
                            instance_id,
                            shell=DocumentShell(
                                identity=f"document:gc-doc-{idx:03d}",
                                document_kind="note",
                                title=f"Doc {idx}",
                                media_type="text/plain",
                                body_digest=doc_d,
                                governance_scope=("default",),
                                lifecycle=DocumentLifecycle(revision=1),
                            ),
                            proposal_name=f"gc-doc-{idx:03d}",
                            accept="if_allowed",
                        )
                with cx.tx(because="Seed ticket schema") as seed:
                    seed.schema(W3CTicket)

                # Seed 10x unrelated captures + claims + citations to scale captures/citation_uses.
                with cx.tx(because=f"Seed {unrelated_count} cited tickets") as tx:
                    for idx in range(unrelated_count):
                        f = ws / f"cap_{idx:03d}.txt"
                        f.write_text(f"ticket line {idx}\n", encoding="utf-8")
                        tx.put(
                            W3CTicket(id=f"t-{idx:03d}", status="open"),
                            cite=FileEvidence.parse(f"cap_{idx:03d}.txt#ticket line {idx}"),
                        )

                instance = get_playbill_manager().get(instance_id)
                operator = ProviderRuntimeOperator(world_dir / "server" / "state")
                for idx in range(unrelated_count):
                    lock_hex = f"{idx + 1:064x}"
                    mat_hex = f"{idx + 10001:064x}"
                    dist_hex = f"{idx + 20001:064x}"
                    dep_digest = f"sha256:{idx + 30001:064x}"
                    env_rel = f"provider-environments/raw-locks/{lock_hex}/sha256-{mat_hex}"
                    env_dir = operator.state_root / env_rel
                    (env_dir / "bin").mkdir(parents=True, exist_ok=True)
                    (env_dir / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
                    (env_dir / "dist.whl").write_bytes(b"w")
                    (env_dir / "lock.txt").write_text("l\n", encoding="utf-8")
                    (env_dir / "manifest.json").write_text("{}", encoding="utf-8")
                    dep_cfg = ProviderDeploymentConfigV1(
                        deployment_digest=dep_digest,
                        distribution_path=f"{env_rel}/dist.whl",
                        lock_path=f"{env_rel}/lock.txt",
                        environment_path=env_rel,
                        environment_manifest_path=f"{env_rel}/manifest.json",
                        environment_pin_key=f"cas-wheel-{idx:024x}+default",
                        interpreter_path=f"{env_rel}/bin/python",
                        provider_runtime_version="0.1.0",
                        installation_verification=ProviderInstallationVerificationV2(
                            deployment_identity_digest=dep_digest,
                            distribution_digest=f"sha256:{dist_hex}",
                            lock_digest=f"sha256:{lock_hex}",
                            materialization_digest=f"sha256:{mat_hex}",
                            environment_manifest_digest="sha256:" + "0" * 64,
                            provider_runtime_version="0.1.0",
                            entrypoints=("demo:run",),
                        ),
                    )
                    operator.register_deployment(dep_cfg)

                # Stop background consumers before opening SQLite step-counting windows.
                get_playbill_manager().consumer_runner.close()

                # Warm accepted CAS index once before measuring steady-state candidate GC
                # (use 2 candidate digests to prove multi-candidate point seeks stay flat too).
                probe_digests = ("sha256:" + "f" * 64, "sha256:" + "d" * 64)
                probe_lock_hex = "e" * 64
                protected_provider_cas_digests(instance, candidate_digests=probe_digests)

                wrapped = _NoFullScanDeployments(operator.deployments)
                operator.deployments = wrapped

                with counting(instance.root) as cas_counts:
                    retained = protected_provider_cas_digests(
                        instance, candidate_digests=probe_digests
                    )
                assert retained == frozenset()

                with counting(instance.root) as env_counts:
                    report = service_gc_provider_custody(
                        instance,
                        operator=operator,
                        candidate_lock_hashes=(probe_lock_hex,),
                    )
                assert report.skipped_reason is None
                return {
                    "cas_sql_statements": int(cas_counts.counts["sql_statements"]),
                    "cas_sql_vm_steps": int(cas_counts.counts["sql_vm_steps"]),
                    "env_sql_statements": int(env_counts.counts["sql_statements"]),
                    "env_sql_vm_steps": int(env_counts.counts["sql_vm_steps"]),
                    "deployment_full_scans": wrapped.full_scans,
                }
            finally:
                gen.close()

    small = _measure_world(tmp_path / "small", unrelated_count=5)
    large = _measure_world(tmp_path / "large", unrelated_count=50)

    assert small["deployment_full_scans"] == 0, small
    assert large["deployment_full_scans"] == 0, large
    assert small["cas_sql_statements"] == large["cas_sql_statements"], (small, large)
    assert small["env_sql_statements"] == large["env_sql_statements"], (small, large)
    # 10x unrelated docs/sources/captures/deployments MUST NOT grow SQL VM steps linearly.
    assert large["cas_sql_vm_steps"] <= max(
        small["cas_sql_vm_steps"] * 1.6, small["cas_sql_vm_steps"] + 50
    ), (small, large)
    assert large["env_sql_vm_steps"] <= max(
        small["env_sql_vm_steps"] * 1.6, small["env_sql_vm_steps"] + 50
    ), (small, large)
