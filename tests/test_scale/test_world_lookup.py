"""Typed Subject lookup and carried-section writes do O(1) request work across sizes."""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar
from unittest.mock import patch

from cruxible_client import Cruxible, Subject
from cruxible_client.authoring import doc_writes
from tests.test_client.test_playbill_sdk_world import _WorldClient


class Package(Subject):
    kind: ClassVar[str] = "sec.package"


def test_first_typed_lookup_does_the_same_request_work_at_20_and_2000_subjects(
    tmp_path: Path,
) -> None:
    measured = []
    for size in (20, 2000):
        client = _WorldClient()
        kinds = ("dev.batch", "sec.package", "sec.vulnerability")
        client.subjects = {
            f"{kinds[index % len(kinds)]}/item-{index:04d}": "live" for index in range(size)
        }
        workspace = tmp_path / str(size)
        workspace.mkdir()
        cx = Cruxible._from_client(  # noqa: SLF001
            client,  # type: ignore[arg-type]
            instance_id="inst_world",
            workspace=workspace,
        )
        assert client.subject_get_requests == [] and client.subject_queries == []

        with patch.object(client, "get", wraps=client.get) as get_call:
            card = cx.get("sec.package/item-0001")
        assert card.identity == "sec.package/item-0001"
        measured.append(
            (
                get_call.call_count,
                len(client.subject_queries),
                client.subject_list_calls,
            )
        )
        cx.close()
    assert measured == [(1, 0, 0), (1, 0, 0)]


def test_carried_section_write_does_constant_work_at_20_and_200_subjects(tmp_path: Path) -> None:
    measured = []
    for size in (20, 200):
        client = _WorldClient()
        client.subjects.update({f"sec.package/unrelated-{i}": "live" for i in range(size)})
        workspace = tmp_path / str(size)
        workspace.mkdir()
        cx = Cruxible._from_client(  # noqa: SLF001
            client,  # type: ignore[arg-type]
            instance_id="inst_world",
            workspace=workspace,
        )
        with patch.object(doc_writes, "_apply", wraps=doc_writes._apply) as apply:
            result = cx.set(
                "sec.vulnerability/cve-2026-69247",
                "sec.vuln.severity",
                "high",
                because="Record the basis",
                evidence=cx.section("notes.md", ("Basis",), text="# Basis\nThe check passed."),
            )
        assert result.docs[0].written
        (request,) = client.write_requests
        assert (
            request.changes[0].evidence.observation.selected_content
            == b"# Basis\nThe check passed.\n\n"
        )
        measured.append(
            (
                apply.call_count,
                len(client.write_requests),
                len(request.docs),
                len(client.subject_get_requests),
                len(client.subject_queries),
                client.subject_list_calls,
            )
        )
        cx.close()
    assert measured == [(1, 1, 1, 0, 0, 0)] * 2
