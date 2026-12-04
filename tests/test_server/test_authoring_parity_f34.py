"""End-to-end server tests for F3.4 authoring parity, protected paths, and vocabulary export."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, CruxibleClient
from cruxible_client.authoring.examples import authoring_example
from cruxible_client.authoring.selectors import SourceSelectionError
from cruxible_client.authoring.source_file import SourceFileError
from cruxible_client.contracts.authoring.inputs import (
    CaptureContractInput,
    ChangeSetInput,
    ContractInput,
)
from cruxible_client.contracts.shapes import StringType
from cruxible_client.contracts.vocabulary_file import VocabularyExportRefused
from cruxible_client.contracts.workspace_layout import VOCABULARY_FILE_PATH


def _transport(http: TestClient) -> CruxibleClient:
    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http  # type: ignore[assignment]
    return transport


def _cx(http: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    (workspace / ".cruxible").mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(_transport(http), instance_id=instance_id, workspace=workspace)


def test_change_set_input_accepts_and_updates_capture_contract_end_to_end(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    http, instance_id, _ = playbill_http
    transport = _transport(http)

    create_payload = ChangeSetInput.model_validate(
        {
            "kind": "change_set",
            "rationale": "Author a Contract and CaptureContract together in one ChangeSetInput.",
            "members": [
                {
                    "kind": "contract",
                    "name": "project.feed-row",
                    "version": 1,
                    "description": "One feed row.",
                    "fields": {"title": "string{max_len: 120}"},
                },
                {
                    "kind": "capture_contract",
                    "name": "project.feed-items",
                    "shape": "http_response",
                    "grade": "observed",
                    "retention": "P30D",
                },
            ],
        }
    )
    assert isinstance(create_payload.members[1], CaptureContractInput)
    submitted = transport.submit_authoring_input(
        instance_id, input=create_payload.model_dump(mode="json")
    )
    assert submitted.model_dump(mode="json")["outcome"]["status"] == "landed", submitted

    # Revise the same CaptureContract using a merge-patch record inside a ChangeSetInput.
    update_payload = ChangeSetInput.model_validate(
        {
            "kind": "change_set",
            "rationale": "Retire CaptureContract inside a ChangeSetInput merge-patch.",
            "members": [
                {
                    "kind": "capture_contract",
                    "capture_contract": {
                        "name": "project.feed-items",
                        "lifecycle": "retired",
                    },
                }
            ],
        }
    )
    updated = transport.submit_authoring_input(
        instance_id, input=update_payload.model_dump(mode="json")
    )
    assert updated.model_dump(mode="json")["outcome"]["status"] == "landed", updated


def test_capability_example_submits_cleanly_with_its_contracts(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    http, instance_id, _ = playbill_http
    transport = _transport(http)

    summary_in = authoring_example("contract")
    summary_out = ContractInput(
        kind="contract",
        name="project.work_items.summary_out",
        version=1,
        description="Summarized work-item status counts.",
        fields={"total": "int{min: 0}"},
    )
    capability = authoring_example("capability")

    bundle = ChangeSetInput(
        kind="change_set",
        rationale="Author the example capability alongside its input and output contracts.",
        members=(summary_in, summary_out, capability),
    )
    submitted = transport.submit_authoring_input(
        instance_id, input=bundle.model_dump(mode="json", by_alias=True)
    )
    assert submitted.model_dump(mode="json")["outcome"]["status"] == "landed", submitted


def test_sdk_protected_cruxible_paths_refuse_cleanly(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    http, instance_id, _ = playbill_http
    workspace = tmp_path / "ws"
    cx = _cx(http, instance_id, workspace)
    (workspace / ".cruxible" / "vocabulary.yaml").write_text(
        "schema_version: 1\n", encoding="utf-8"
    )

    with pytest.raises(SourceFileError) as add_exc:
        cx.sources.add(".cruxible/vocabulary.yaml")
    assert add_exc.value.error_code == "cruxible.doc.protected_path"

    with pytest.raises(SourceSelectionError) as file_exc:
        cx.file(".cruxible/vocabulary.yaml")
    assert "cruxible.doc.protected_path" in str(file_exc.value)
    assert "sources.add" not in str(file_exc.value)


def test_vocabulary_export_preserves_pending_edit_protection(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    http, instance_id, _ = playbill_http
    workspace = tmp_path / "ws"
    cx = _cx(http, instance_id, workspace)

    changes = cx.changes(rationale="Seed one kind for vocabulary export check.")
    changes.field(
        "dev.item",
        "slug",
        StringType(min_len=1, max_len=64),
        description="Readable slug.",
        key=True,
    )
    changes.subject_kind(name="dev.item", description="A work item.")
    prepared = changes.prepare()
    assert not prepared.refused, prepared.diagnostics
    assert prepared.submit().outcome.status == "landed"
    cx.refresh()

    cx.vocabulary.export()
    vocab_path = workspace / VOCABULARY_FILE_PATH
    data = yaml.safe_load(vocab_path.read_text(encoding="utf-8"))
    data["kinds"]["dev.item"]["description"] = "Edited locally but not yet applied."
    edited_text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    vocab_path.write_text(edited_text, encoding="utf-8")

    with pytest.raises(VocabularyExportRefused) as refused:
        cx.vocabulary.export()
    assert refused.value.error_code == "cruxible.vocabulary.export_refused"
    assert vocab_path.read_text(encoding="utf-8") == edited_text

    # Explicit force=True overwrites the local edit cleanly.
    cx.vocabulary.export(force=True)
    reset_data = yaml.safe_load(vocab_path.read_text(encoding="utf-8"))
    assert reset_data["kinds"]["dev.item"]["description"] == "A work item."
