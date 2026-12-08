"""Regression tests for pre-rev-76 auto-source lowering in doc_writes.py."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Subject, TxRefusalError, cite
from cruxible_client.authoring.files import ensure_catalog_entries
from cruxible_client.authoring.selectors import workspace_files
from cruxible_client.authoring.signing import LocalEd25519ApprovalSigner
from cruxible_client.contracts.attestations import ApprovalStatement
from cruxible_client.contracts.errors import WriteRefusalError
from cruxible_client.contracts.sources import WorkspaceSourceSpec
from cruxible_client.contracts.types import CompilerCoordinate
from cruxible_client.contracts.write import (
    FileEvidence,
    SetChange,
    WriteRequest,
    WriteSourceRegistration,
)
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.compiler.compiler import (
    COMPILER_REVISION_73,
    COMPILER_REVISION_74,
    COMPILER_REVISION_75,
    CURRENT_COMPILER,
)
from cruxible_core.governance.keys import (
    generate_client_principal_key,
    public_key_hex_from_private_file,
)
from cruxible_core.runtime.permissions import reset_permissions
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.app import create_app
from cruxible_core.server.credentials import reset_runtime_credential_store
from cruxible_core.server.registry import get_registry, reset_registry


class _Task(Subject):
    kind: ClassVar[str] = "compat.task"
    title: str
    summary: str = ""


@contextmanager
def _http_instance_at_compiler(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    compiler: CompilerCoordinate,
    *,
    instance_id: str = "inst_pre_rev76",
) -> Iterator[tuple[TestClient, Cruxible, str, Path, Path]]:
    state = root / "server-state"
    workspace = root / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state))
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()
    registered = get_registry().create_governed_instance_with_id(instance_id)
    managed = Path(registered.record.location)
    owner = generate_client_principal_key(
        root / "owner-custody",
        principal_id="operator",
        kind="ordinary",
        forbidden_roots=(managed,),
    )
    reviewer = generate_client_principal_key(
        root / "reviewer-custody",
        principal_id="reviewer",
        kind="ordinary",
        forbidden_roots=(managed,),
    )
    with TestClient(create_app()) as client:
        with monkeypatch.context() as patch:
            patch.setattr(
                "cruxible_core.runtime.instance.current_compiler_coordinate",
                lambda: compiler,
            )
            initialized = client.post(
                f"/api/v1/{instance_id}/init",
                json={
                    "require_independent_approval": False,
                    "principals": [
                        owner.principal.model_dump(mode="json"),
                        reviewer.principal.model_dump(mode="json"),
                    ],
                },
            )
            assert initialized.status_code == 200, initialized.text
        transport = CruxibleClient(base_url="http://testserver")
        transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
        cx = Cruxible._from_client(  # noqa: SLF001
            transport,
            instance_id=instance_id,
            workspace=workspace,
            clock=lambda: datetime(2026, 12, 7, 12, tzinfo=UTC),
        )
        assert transport.head(instance_id).coordinate.compiler_digest == compiler.rule_digest
        yield client, cx, instance_id, workspace, reviewer.private_key_path
    get_playbill_manager().clear()
    reset_runtime_credential_store()
    reset_registry()
    reset_permissions()


def _activate_compiler_upgrade(
    transport: CruxibleClient,
    instance_id: str,
    signer_key: Path,
    *,
    principal_id: str = "reviewer",
) -> None:
    proposed = transport.propose_compiler_upgrade(
        instance_id,
        target=CURRENT_COMPILER,
        proposal_name="upgrade-to-current",
    )
    assert proposed.status == "admitted", proposed
    proposal_id = proposed.proposal["admission"]["proposal_id"]
    signer = LocalEd25519ApprovalSigner.open(
        signer_id=principal_id,
        private_key_path=signer_key,
        expected_public_key=public_key_hex_from_private_file(signer_key),
        forbidden_roots=(),
    )
    transport.approve_proposal(
        instance_id,
        proposal_id,
        signer_id=principal_id,
        signer=lambda stmt: signer.sign(ApprovalStatement.model_validate(stmt)).model_dump(
            mode="json"
        ),
        hold=True,
    )
    transport.activate_proposal(instance_id, proposal_id)


def _read_legacy_catalog_names(workspace: Path) -> dict[str, str]:
    cat_path = workspace / ".cruxible" / "files.yaml"
    assert cat_path.is_file(), f"expected {cat_path} to exist"
    catalog = workspace_files(workspace)
    return {entry.name: entry.locator for entry in catalog.file_entries}


@pytest.mark.parametrize(
    "compiler",
    [COMPILER_REVISION_73, COMPILER_REVISION_74, COMPILER_REVISION_75],
    ids=["rev73", "rev74", "rev75"],
)
def test_pre_rev76_workspace_citations_and_notes_skip_auto_sources_and_preserve_explicit_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compiler: CompilerCoordinate
) -> None:
    """Revisions 73/74/75 skip auto WriteSourceRegistration while keeping explicit rev-76 gates."""

    with _http_instance_at_compiler(tmp_path, monkeypatch, compiler) as (
        _client,
        cx,
        instance_id,
        workspace,
        _reviewer_key,
    ):
        with cx.tx(because="Declare task schema") as tx:
            tx.schema(_Task)

        # Pre-catalogue one source file and one notes file in legacy .cruxible/files.yaml.
        cat_src = workspace / "docs" / "existing.md"
        cat_src.parent.mkdir(parents=True, exist_ok=True)
        cat_src.write_text("# Existing\n\nFact alpha.\n", encoding="utf-8")
        cat_note = workspace / "notes" / "existing_note.md"
        cat_note.parent.mkdir(parents=True, exist_ok=True)
        cat_note.write_text("# Log\n\nInitial line.\n", encoding="utf-8")
        ensure_catalog_entries(
            workspace,
            [("existing-doc", cat_src), ("existing-log", cat_note)],
        )

        # Uncatalogued workspace files (one cited, one created by tx.note).
        new_src = workspace / "docs" / "fresh.md"
        new_src.write_text("# Fresh\n\nFact beta.\nFact beta v2.\n", encoding="utf-8")
        whole_src = workspace / "docs" / "whole.md"
        whole_src.write_text("Entire file body.\n", encoding="utf-8")

        submitted_sources: list[tuple[WriteSourceRegistration, ...]] = []
        orig_write = cx._client.write

        def spy_write(iid: str, *, request: WriteRequest) -> Any:
            submitted_sources.append(request.sources)
            return orig_write(iid, request=request)

        cx._client.write = spy_write  # type: ignore[method-assign]
        try:
            # 1. Cite already-catalogued file + append tx.note to already-catalogued file.
            with cx.tx(because="Cite and note already-catalogued files") as tx:
                ref1 = tx.put(
                    _Task(id="t1", title="Alpha"),
                    cite=cite("docs/existing.md#Fact alpha."),
                )
                tx.note(
                    "notes/existing_note.md",
                    heading="Entry 1",
                    text="Recorded on pre-rev-76 instance.",
                    about=[ref1],
                )
            assert tx.receipt is not None and tx.receipt.status == "accepted"
            assert tx.receipt.outcome is not None and tx.receipt.outcome.catalogued == ()

            # 2. Cite uncatalogued file + append tx.note creating uncatalogued file + whole-file.
            with cx.tx(because="Cite and note uncatalogued files") as tx:
                ref2 = tx.put(
                    _Task(id="t2", title="Beta"),
                    cite=cite("docs/fresh.md#Fact beta."),
                )
                tx.put(
                    _Task(id="t3", title="Whole"),
                    cite=cite("docs/whole.md", whole=True),
                )
                tx.note(
                    "notes/brand_new.md",
                    heading="First",
                    text="Created without rev-76 ledger registration.",
                    about=[ref2],
                )
            assert tx.receipt is not None and tx.receipt.status == "accepted"
            assert tx.receipt.outcome is not None
            catalogued_names = {item.name for item in tx.receipt.outcome.catalogued if item.written}
            assert catalogued_names == {"doc-docs-fresh.md", "doc-docs-whole.md"}
            assert (workspace / "notes" / "brand_new.md").is_file()

            # Legacy .cruxible/files.yaml contains all pre-existing and newly cited/edited files.
            catalog_map = _read_legacy_catalog_names(workspace)
            assert catalog_map["existing-doc"] == "docs/existing.md"
            assert catalog_map["existing-log"] == "notes/existing_note.md"
            assert catalog_map["doc-docs-fresh.md"] == "docs/fresh.md"
            assert catalog_map["doc-docs-whole.md"] == "docs/whole.md"
            assert catalog_map["doc-notes-brand_new.md"] == "notes/brand_new.md"

            # 3. Rebind on the newly catalogued file succeeds without auto-sources.
            new_src.write_text("# Fresh\n\nFact beta updated.\nFact beta v2.\n", encoding="utf-8")
            with cx.tx(because="Rebind after local edit") as tx:
                tx.rebind("compat.task/t2#title", cite=cite("docs/fresh.md#Fact beta updated."))
            assert tx.receipt is not None and tx.receipt.status == "accepted"

            # None of the pre-existing operations emitted WriteRequest.sources.
            assert submitted_sources
            assert all(src == () for src in submitted_sources), submitted_sources
            assert cx._client.list_sources(instance_id).items == ()
        finally:
            cx._client.write = orig_write  # type: ignore[method-assign]

        # 4. Explicit rev-76+ operations MUST still refuse with source_requires_compiler_upgrade.
        add_result = cx.sources.add("explicit-src", "docs/existing.md")
        assert add_result.status == "refused", add_result
        assert "cruxible.authoring.source_requires_compiler_upgrade" in add_result.model_dump_json()

        ext_file = tmp_path / "external_snap.txt"
        ext_file.write_text("Snapshot evidence payload.\n", encoding="utf-8")
        with pytest.raises(TxRefusalError) as snap_exc:
            with cx.tx(because="Attempt snapshot citation on pre-rev-76") as tx:
                tx.put(
                    _Task(id="t-snap", title="Snap"),
                    cite=cite(str(ext_file), snapshot=True),
                )
        assert snap_exc.value.error_code == "cruxible.authoring.source_requires_compiler_upgrade"

        explicit_req = WriteRequest(
            because="Explicit caller-supplied WriteRequest.sources on pre-rev-76",
            changes=(
                SetChange(
                    subject="compat.task/t1",
                    field="summary",
                    value="Explicit source test",
                    evidence=FileEvidence.from_anchor("docs/existing.md", "Fact alpha."),
                ),
            ),
            sources=(
                WriteSourceRegistration(
                    source_id="explicit-inline",
                    spec=WorkspaceSourceSpec(root="default", path="docs/existing.md"),
                    media_type="text/markdown",
                ),
            ),
            surface="sdk",
            full_coordinate=True,
        )
        with pytest.raises(WriteRefusalError) as explicit_exc:
            cx._write(explicit_req)  # noqa: SLF001
        assert (
            explicit_exc.value.error_code == "cruxible.authoring.source_requires_compiler_upgrade"
        )


def test_live_client_source_admission_cache_reuses_at_head_and_refreshes_after_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One live client caches pre-rev-76 per head OID and flips immediately after upgrade."""

    with _http_instance_at_compiler(
        tmp_path, monkeypatch, COMPILER_REVISION_74, instance_id="inst_live_upgrade"
    ) as (_client, cx, instance_id, workspace, reviewer_key):
        with cx.tx(because="Declare task schema") as tx:
            tx.schema(_Task)

        f1 = workspace / "docs" / "one.md"
        f2 = workspace / "docs" / "two.md"
        f3 = workspace / "docs" / "three.md"
        f1.parent.mkdir(parents=True, exist_ok=True)
        f1.write_text("Line one.\n", encoding="utf-8")
        f2.write_text("Line two.\n", encoding="utf-8")
        f3.write_text("Line three.\n", encoding="utf-8")

        head_calls = 0
        orig_head = cx._client.head

        def counting_head(iid: str, *args: Any, **kwargs: Any) -> Any:
            nonlocal head_calls
            head_calls += 1
            return orig_head(iid, *args, **kwargs)

        cx._client.head = counting_head  # type: ignore[method-assign]
        try:
            # First write probes head once and caches (accepted_oid, False).
            with cx.tx(because="First write on rev 74") as tx:
                tx.put(_Task(id="t1", title="One"), cite=cite("docs/one.md#Line one."))
            assert head_calls == 1
            assert cx._client.list_sources(instance_id).items == ()

            # Second write on same live client hits the cached head OID (no extra head() call).
            with cx.tx(because="Second write on rev 74") as tx:
                tx.put(_Task(id="t2", title="Two"), cite=cite("docs/two.md#Line two."))
            assert head_calls == 1
            assert cx._client.list_sources(instance_id).items == ()
            before_catalog = _read_legacy_catalog_names(workspace)
            assert set(before_catalog) == {"doc-docs-one.md", "doc-docs-two.md"}

            # Activate governed upgrade to CURRENT_COMPILER (rev 77) while client stays live.
            _activate_compiler_upgrade(cx._client, instance_id, reviewer_key)
            assert orig_head(instance_id).coordinate.compiler_digest == CURRENT_COMPILER.rule_digest

            # Next write sees new head OID, refreshes head(), and auto-registers governed source.
            with cx.tx(because="First write after rev 77 upgrade") as tx:
                tx.put(_Task(id="t3", title="Three"), cite=cite("docs/three.md#Line three."))
            assert head_calls == 2
            listed = cx._client.list_sources(instance_id, source_id="doc-docs-three.md")
            assert len(listed.items) == 1
            assert listed.items[0].source.source_id == "doc-docs-three.md"
            # Legacy .cruxible/files.yaml was NOT mutated after upgrading to rev 77.
            after_catalog = _read_legacy_catalog_names(workspace)
            assert set(after_catalog) == {"doc-docs-one.md", "doc-docs-two.md"}
        finally:
            cx._client.head = orig_head  # type: ignore[method-assign]


def test_tx_refusal_error_does_not_double_prefix_local_write_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Local WriteRefusalError (outcome=None) wraps cleanly without duplicated code or repair."""

    with _http_instance_at_compiler(
        tmp_path, monkeypatch, CURRENT_COMPILER, instance_id="inst_tx_wrap"
    ) as (_client, cx, _instance_id, _workspace, _reviewer_key):
        with pytest.raises(TxRefusalError) as caught:
            with cx.tx(because="Cite missing file") as tx:
                tx.put(_Task(id="t1", title="Missing"), cite=cite("missing.md#Absent"))
        err = caught.value
        assert err.error_code == "cruxible.doc.file_missing"
        assert err.outcome is None
        assert str(err).count("cruxible.doc.file_missing:") == 1
        assert err.message == err.detail
        assert not err.message.startswith("cruxible.doc.file_missing:")
