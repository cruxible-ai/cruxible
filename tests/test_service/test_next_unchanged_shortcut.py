"""Tests for Item 3: fast full ``next`` via hash-compared unchanged source observations."""

from __future__ import annotations

import ast
import base64
import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from cruxible_client.authoring.selectors import source_content_for_observation
from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage
from cruxible_client.authoring.write_evidence import observe_evidence
from cruxible_client.contracts.authoring.models import (
    WorkingAnchorWindow,
    WorkingDigestCoordinate,
    WorkingSelectionObservation,
)
from cruxible_client.contracts.captures import (
    foreign_source_capture_contract,
    snapshot_source_capture_contract,
)
from cruxible_client.contracts.declared_blocks import (
    ProjectionProcessingPolicy,
    _projection_processing_policy,
)
from cruxible_client.contracts.errors import ReadRefusalError
from cruxible_client.contracts.policies import (
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
)
from cruxible_client.contracts.sources import (
    RemoteSourceSpec,
    SnapshotSourceSpec,
    WorkspaceSourceSpec,
)
from cruxible_client.contracts.write import (
    CaptureEvidence,
    FileEvidence,
    SectionEvidence,
    WriteRequest,
    WriteSourceRegistration,
)
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.consumers.next import facts as next_facts
from cruxible_core.coverage.contracts import CoverageAccessProfile
from cruxible_core.runtime import playbill_api
from cruxible_core.server.app import create_app
from cruxible_core.server.routes import playbill as playbill_routes
from cruxible_core.service.authoring.write_verbs import service_playbill_write
from cruxible_core.service.discovery.next import (
    NextRequest,
    NextSourceObservation,
    NextWorkspaceObservation,
    service_playbill_next,
)
from cruxible_core.service.procedures.source_inputs import service_admit_source_capture
from tests.core_support._support import initialize_local
from tests.core_support._write_support import KIND, SELF_SOURCE, caller, seed_write_vocabulary
from tests.support.claim_types import claim_type as build_claim_type

_ACCESS = CoverageAccessProfile(
    profile_id="test-next-fast",
    permitted_access_classes=("instance", "public"),
)

_FILES = (
    ("ws.unchanged_whole", "unchanged_whole.md"),
    ("ws.unchanged_section", "unchanged_section.md"),
    ("ws.unchanged_lines", "unchanged_lines.md"),
    ("ws.changed_section", "changed_section.md"),
    ("ws.moved_text", "moved_text.md"),
    ("ws.missing_file", "missing_file.md"),
    ("ws.multi_version", "multi_version.md"),
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _write_catalog(workspace: Path) -> None:
    lines = ["tag: playbill-source-catalog-v1", "catalog_kind: portable", "entries:"]
    for sid, rel in _FILES:
        lines.extend([f"  - name: {sid}", f"    locator: {rel}"])
    (workspace / ".cruxible").mkdir(parents=True, exist_ok=True)
    (workspace / ".cruxible" / "files.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _fake_manager(instance: Any) -> Any:
    class _FakeManager:
        consumer_runner = type("R", (), {"running": False})()

        def get(self, _id: str) -> Any:
            return instance

        def provider_runtime_operator(self) -> Any:
            return type("Op", (), {"lane_status": lambda self: ("available", None, None)})()

        def workspace_file_reader(self, *_args: Any) -> Any:
            return None

    return _FakeManager()


@contextmanager
def _http_client(
    instance: Any,
    *,
    cov_requests: list[dict[str, Any]] | None = None,
    next_requests: list[dict[str, Any]] | None = None,
) -> Iterator[tuple[CruxibleClient, TestClient]]:
    """Mount the FastAPI app against ``instance`` and yield ``(CruxibleClient, TestClient)``."""

    with (
        patch.object(playbill_api, "get_playbill_manager", return_value=_fake_manager(instance)),
        patch.object(playbill_routes, "resolve_server_instance_id", side_effect=lambda x: x),
    ):
        app = create_app()
        with TestClient(app) as http:
            if cov_requests is not None or next_requests is not None:
                orig_post = http.post

                def recording_post(url: str, *args: Any, **kwargs: Any) -> Any:
                    if url.endswith("/coverage/resolve") and cov_requests is not None:
                        cov_requests.append(kwargs.get("json", {}))
                    elif url.endswith("/next") and next_requests is not None:
                        next_requests.append(kwargs.get("json", {}))
                    return orig_post(url, *args, **kwargs)

                http.post = recording_post  # type: ignore[method-assign]
            client = CruxibleClient(base_url="http://testserver")
            client._client = http  # type: ignore[assignment]
            yield client, http


def _run_next_scan(
    client: CruxibleClient,
    instance_id: str,
    workspace: Path,
    *,
    now_iso: str,
    profile: dict[str, Any],
    allow_unchanged_shortcut: bool = True,
) -> tuple[dict[str, object], Any]:
    """Run one workspace observation + ``client.next`` call with optional shortcut toggle."""

    obs, coord = observe_next_workspace_with_coverage(
        client,
        instance_id,
        workspace,
        access_profile=profile,
        allow_unchanged_shortcut=allow_unchanged_shortcut,
    )
    res = client.next(
        instance_id,
        evaluation_time=now_iso,
        access_profile=profile,
        at=coord,
        workspace_observation=obs,
        full_ids=True,
    )
    return obs, res


def _run_fast_and_full_next(
    client: CruxibleClient,
    instance_id: str,
    workspace: Path,
    *,
    now_iso: str,
    profile: dict[str, Any],
) -> tuple[dict[str, object], Any, dict[str, object], Any]:
    """Run paired fast-shortcut and full-scan ``next`` calls against the same instance."""

    fast_obs, fast_res = _run_next_scan(
        client,
        instance_id,
        workspace,
        now_iso=now_iso,
        profile=profile,
        allow_unchanged_shortcut=True,
    )
    full_obs, full_res = _run_next_scan(
        client,
        instance_id,
        workspace,
        now_iso=now_iso,
        profile=profile,
        allow_unchanged_shortcut=False,
    )
    return fast_obs, fast_res, full_obs, full_res


def _seed_workspace_world(tmp_path: Path, *, mutate: bool = True) -> dict[str, Any]:
    instance, owner = initialize_local(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)

    contracts = tuple(foreign_source_capture_contract(sid) for sid, _ in _FILES)
    admitted = tuple(sorted((SELF_SOURCE.identity.name, *(c.identity.name for c in contracts))))
    note_ct = build_claim_type(
        predicate=f"{KIND}.note",
        allowed_subject_kinds=(KIND,),
        value_type={"type": "string"},
        cardinality="many",
        permitted_roles=("observation",),
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
            rules=(
                ClaimEvidenceAdmissionRule(
                    rule_id="source",
                    claim_roles=("observation",),
                    capture_contracts=admitted,
                    admission="direct",
                    subject_binding="exact_claim_subject",
                ),
            )
        ),
    )
    seed_write_vocabulary(
        instance,
        claim_types=(note_ct,),
        capture_contracts=contracts,
    )
    _write_catalog(workspace)

    # Create all 7 files on disk.
    (workspace / "unchanged_whole.md").write_text(
        "# Whole\nWhole file body unchanged.\n", encoding="utf-8"
    )
    (workspace / "unchanged_section.md").write_text(
        "# Doc\n\n## Spec\nExact section body unchanged.\n", encoding="utf-8"
    )
    (workspace / "unchanged_lines.md").write_text(
        "line 1 header\nline 2 target alpha\nline 3 target beta\nline 4 footer\n",
        encoding="utf-8",
    )
    (workspace / "changed_section.md").write_text(
        "# Changed\n\n## Rules\nOriginal rule text.\n", encoding="utf-8"
    )
    (workspace / "moved_text.md").write_text(
        "# Moved\n\nUNIQUE_MOVED_CLAUSE: stays verbatim after header insertion.\n",
        encoding="utf-8",
    )
    (workspace / "missing_file.md").write_text(
        "# Missing\nWill be deleted from disk.\n", encoding="utf-8"
    )
    (workspace / "multi_version.md").write_text(
        "# Multi\n\nCLAUSE_V1: present in version one.\n", encoding="utf-8"
    )

    # Register governed workspace sources so deletion produces `gone`.
    source_regs = [
        WriteSourceRegistration(
            source_id=sid,
            spec=WorkspaceSourceSpec(root="default", path=rel),
        ).model_dump(mode="json")
        for sid, rel in _FILES
    ]

    def _obs(ev: FileEvidence | SectionEvidence) -> dict[str, Any]:
        observed = observe_evidence(ev, workspace=workspace)
        assert observed is not None
        return observed.model_dump(mode="json")

    def _whole_obs(rel: str, sid: str) -> dict[str, Any]:
        raw = (workspace / rel).read_bytes()
        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        return FileEvidence(
            file=rel,
            whole=True,
            observation=WorkingSelectionObservation(
                source_id=sid,
                coordinate=WorkingDigestCoordinate(
                    source_content_digest=digest,
                    source_byte_length=len(raw),
                ),
                source_content_base64=source_content_for_observation(raw),
                selected_content_base64=base64.b64encode(raw).decode("ascii"),
                selected_bytes_digest=digest,
                selector=WorkingAnchorWindow(
                    anchor="(whole file)",
                    start_byte=0,
                    end_byte=len(raw),
                    observed_occurrence_count=1,
                    whole=True,
                ),
            ),
        ).model_dump(mode="json")

    first = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Register workspace sources and initial citations.",
                "full_ids": True,
                "sources": source_regs,
                "changes": [
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-1",
                        "field": "note",
                        "value": "whole-note",
                        "evidence": _whole_obs("unchanged_whole.md", "ws.unchanged_whole"),
                    },
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-1",
                        "field": "note",
                        "value": "section-note",
                        "evidence": _obs(
                            SectionEvidence(file="unchanged_section.md", section=("Doc", "Spec"))
                        ),
                    },
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-1",
                        "field": "note",
                        "value": "lines-note",
                        "evidence": _obs(FileEvidence(file="unchanged_lines.md", lines=(2, 3))),
                    },
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-1",
                        "field": "note",
                        "value": "changed-section-note",
                        "evidence": _obs(
                            SectionEvidence(file="changed_section.md", section=("Changed", "Rules"))
                        ),
                    },
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-1",
                        "field": "note",
                        "value": "moved-text-note",
                        "evidence": _obs(FileEvidence(file="moved_text.md#UNIQUE_MOVED_CLAUSE")),
                    },
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-1",
                        "field": "note",
                        "value": "missing-file-note",
                        "evidence": _whole_obs("missing_file.md", "ws.missing_file"),
                    },
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-1",
                        "field": "note",
                        "value": "multi-v1-note",
                        "evidence": _obs(FileEvidence(file="multi_version.md#CLAUSE_V1")),
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert first.status == "accepted", first

    if mutate:
        # Update multi_version.md to v2 (replacing CLAUSE_V1 so v1 drifts while v2 stays current)
        # and add a second live Claim citing multi_version.md at v2 -> multi-version file!
        (workspace / "multi_version.md").write_text(
            "# Multi\n\nCLAUSE_V2: present in version two.\n", encoding="utf-8"
        )
        second = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {
                    "because": "Add second live citation at v2 of multi_version.md.",
                    "full_ids": True,
                    "changes": [
                        {
                            "op": "add",
                            "subject": f"{KIND}/wi-2",
                            "field": "note",
                            "value": "multi-v2-note",
                            "evidence": _obs(FileEvidence(file="multi_version.md#CLAUSE_V2")),
                        }
                    ],
                }
            ),
            caller=caller(),
        )
        assert second.status == "accepted", second

        # Mutate changed_section.md (keeping length >= original window so drift_state='changed'),
        # move text in moved_text.md, delete missing_file.md.
        (workspace / "changed_section.md").write_text(
            "# Changed\n\n## Rules\nModified rule text with new detail.\n", encoding="utf-8"
        )
        (workspace / "moved_text.md").write_text(
            "# Moved\n"
            + ("filler line\n" * 10)
            + "\nUNIQUE_MOVED_CLAUSE: stays verbatim after header insertion.\n",
            encoding="utf-8",
        )
        (workspace / "missing_file.md").unlink()

    now = datetime.now(UTC) + timedelta(minutes=1)
    next_facts.catch_up(instance, now=now)
    return {"instance": instance, "owner": owner, "workspace": workspace, "now": now}


def test_fast_full_next_matches_full_scan_across_all_file_and_citation_kinds(
    tmp_path: Path,
) -> None:
    """Fast hash-shortcut full next matches full scan across changed, unchanged, missing,
    moved-text, multi-version, section, line, and whole-file citations without uploading
    unchanged contents."""

    world = _seed_workspace_world(tmp_path, mutate=True)
    instance = world["instance"]
    workspace = world["workspace"]
    now_iso = world["now"].isoformat().replace("+00:00", "Z")

    cov_requests: list[dict[str, Any]] = []
    next_requests: list[dict[str, Any]] = []
    profile = _ACCESS.model_dump(mode="json")

    with _http_client(instance, cov_requests=cov_requests, next_requests=next_requests) as (
        client,
        _http,
    ):
        # 1. Fast path, as every ``next`` surface asks for it.
        _fast_obs, fast_res = _run_next_scan(
            client,
            instance.descriptor.instance_id,
            workspace,
            now_iso=now_iso,
            profile=profile,
        )

        # Assert ONLY changed, moved-text, and multi-version files went to /coverage/resolve.
        assert len(cov_requests) == 1
        sent_to_cov = sorted(obs["source"]["identity"] for obs in cov_requests[0]["observations"])
        assert sent_to_cov == [
            "ws.changed_section",
            "ws.moved_text",
            "ws.multi_version",
        ]

        # Assert unchanged files are stated as `unchanged: True` on /next with no proofs.
        assert len(next_requests) == 1
        sent_sources = {
            item["source_id"]: item
            for item in next_requests[0]["workspace_observation"]["source_observations"]
        }
        for unchanged_id in (
            "ws.unchanged_whole",
            "ws.unchanged_section",
            "ws.unchanged_lines",
        ):
            entry = sent_sources[unchanged_id]
            assert entry.get("unchanged") is True
            assert entry["occurrences"] == []
            assert entry["commitment_scan_proofs"] == []
            assert entry["citation_window_observations"] == []
        for changed_id in ("ws.changed_section", "ws.moved_text", "ws.multi_version"):
            assert not sent_sources[changed_id].get("unchanged")
        assert "ws.missing_file" not in sent_sources

        # 2. Full scan path (allow_unchanged_shortcut=False).
        cov_requests.clear()
        _full_obs, full_res = _run_next_scan(
            client,
            instance.descriptor.instance_id,
            workspace,
            now_iso=now_iso,
            profile=profile,
            allow_unchanged_shortcut=False,
        )

        # Exact parity: identical rows and identical result_digest!
        assert fast_res.items == full_res.items
        assert fast_res.result_digest == full_res.result_digest

        # Verify expected drift outcomes: changed_section=changed, missing_file=gone,
        # multi_version v1=changed (v2 stays clean), moved_text & unchanged files stay clean!
        drifted = {
            item.detail["logical_source"]["identity"]: item.detail["drift_state"]
            for item in fast_res.items
            if item.reason == "citation_drifted"
        }
        assert drifted == {
            "ws.changed_section": "changed",
            "ws.missing_file": "gone",
            "ws.multi_version": "changed",
        }


def test_all_unchanged_workspace_makes_zero_coverage_resolve_requests(tmp_path: Path) -> None:
    """When every cited file is unchanged, /coverage/resolve is never called at all."""

    world = _seed_workspace_world(tmp_path, mutate=False)
    instance = world["instance"]
    workspace = world["workspace"]
    now_iso = world["now"].isoformat().replace("+00:00", "Z")
    cov_requests: list[dict[str, Any]] = []
    profile = _ACCESS.model_dump(mode="json")

    with _http_client(instance, cov_requests=cov_requests) as (client, _http):
        fast_obs, fast_res = _run_next_scan(
            client,
            instance.descriptor.instance_id,
            workspace,
            now_iso=now_iso,
            profile=profile,
        )
        assert len(cov_requests) == 0
        assert len(fast_obs["source_observations"]) == len(_FILES)  # type: ignore[arg-type]
        assert all(item.get("unchanged") is True for item in fast_obs["source_observations"])  # type: ignore[union-attr]
        _full_obs, full_res = _run_next_scan(
            client,
            instance.descriptor.instance_id,
            workspace,
            now_iso=now_iso,
            profile=profile,
            allow_unchanged_shortcut=False,
        )
        assert len(cov_requests) == 1
        assert fast_res.items == full_res.items == []
        assert fast_res.result_digest == full_res.result_digest


def test_daemon_verifies_claimed_hash_and_rejects_spoofed_unchanged(tmp_path: Path) -> None:
    """The daemon never blindly trusts unchanged=True when observed_source_digest disagrees."""

    world = _seed_workspace_world(tmp_path, mutate=False)
    instance = world["instance"]
    now = world["now"]
    wrong_digest = "sha256:" + "0" * 64

    spoofed = NextWorkspaceObservation(
        observed_roots=("default",),
        observed_source_ids=("ws.unchanged_section", "ws.unchanged_whole"),
        source_observations=(
            NextSourceObservation(
                source_id="ws.unchanged_section",
                observed_source_digest=wrong_digest,
                byte_length=10,
                marker_summaries=(),
                occurrences=(),
                commitment_scan_proofs=(),
                citation_window_observations=(),
                scan_notes=(),
                marker_notes=(),
                unchanged=True,
            ),
            NextSourceObservation(
                source_id="ws.unchanged_whole",
                observed_source_digest=wrong_digest,
                byte_length=10,
                marker_summaries=(),
                occurrences=(),
                commitment_scan_proofs=(),
                citation_window_observations=(),
                scan_notes=(),
                marker_notes=(),
                unchanged=True,
            ),
        ),
    )
    res = service_playbill_next(
        instance,
        request=NextRequest(
            evaluation_time=now,
            access_profile=_ACCESS,
            workspace_observation=spoofed,
            full_ids=True,
        ),
    )
    by_source: dict[str, str] = {}
    for item in res.items:
        if not isinstance(item.detail, dict):
            continue
        if "source_id" in item.detail:
            by_source[str(item.detail["source_id"])] = item.reason
        elif isinstance(item.detail.get("logical_source"), dict):
            by_source[str(item.detail["logical_source"]["identity"])] = item.reason
    # Whole-file citation reports drifted (changed); section citation refuses to pass as clean
    # and reports citation_source_unobserved because no scan proof backs the mismatched hash.
    assert by_source["ws.unchanged_whole"] == "citation_drifted"
    assert by_source["ws.unchanged_section"] == "citation_source_unobserved"


def test_backward_and_forward_compatibility_with_older_daemon_and_older_client(
    tmp_path: Path,
) -> None:
    """New client -> older daemon falls back to full scan; older client -> new daemon works."""

    world = _seed_workspace_world(tmp_path, mutate=False)
    instance = world["instance"]
    workspace = world["workspace"]
    now_iso = world["now"].isoformat().replace("+00:00", "Z")

    profile = _ACCESS.model_dump(mode="json")
    with _http_client(instance) as (client, _http):
        # 1. Older client -> new daemon: GET /sources without include_citation_digests omits
        # citation_source_digests so strict extra="forbid" older clients parse cleanly.
        raw_old_client = client._list_sources_raw_json(
            instance.descriptor.instance_id,
            source_class="workspace",
            cited_only=True,
            include_unregistered_cited=True,
        )
        assert "citation_source_digests" not in raw_old_client

        # 2. New client -> older daemon: simulate an older daemon that ignores
        # include_citation_digests and returns no citation_source_digests key.
        orig_raw = client._list_sources_raw_json

        def older_daemon_list_sources(*args: Any, **kwargs: Any) -> dict[str, Any]:
            kwargs.pop("include_citation_digests", None)
            payload = orig_raw(*args, **kwargs)
            payload.pop("citation_source_digests", None)
            return payload

        with patch.object(client, "_list_sources_raw_json", side_effect=older_daemon_list_sources):
            obs, res = _run_next_scan(
                client,
                instance.descriptor.instance_id,
                workspace,
                now_iso=now_iso,
                profile=profile,
            )
        # Client fell back to full scan and omitted `unchanged` on the wire!
        assert len(obs["source_observations"]) == len(_FILES)  # type: ignore[arg-type]
        assert all("unchanged" not in item for item in obs["source_observations"])  # type: ignore[union-attr]
        assert res.items == []
        assert json.dumps(obs)  # serializable without unknown fields


def _seed_custom_world(
    tmp_path: Path,
    *,
    files: tuple[tuple[str, str, str], ...],
    restricted_source_ids: frozenset[str] = frozenset(),
    extra_contracts: tuple[Any, ...] = (),
) -> tuple[Any, Path]:
    """Seed an instance + workspace with custom files and optional restricted CaptureContracts."""

    instance, _owner = initialize_local(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)

    contracts: list[Any] = list(extra_contracts)
    for sid, _rel, _body in files:
        c = foreign_source_capture_contract(sid)
        if sid in restricted_source_ids:
            c = c.model_copy(update={"body_access": "restricted"})
        contracts.append(c)
    admitted = tuple(sorted({SELF_SOURCE.identity.name, *(c.identity.name for c in contracts)}))
    note_ct = build_claim_type(
        predicate=f"{KIND}.note",
        allowed_subject_kinds=(KIND,),
        value_type={"type": "string"},
        cardinality="many",
        permitted_roles=("observation",),
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
            rules=(
                ClaimEvidenceAdmissionRule(
                    rule_id="source",
                    claim_roles=("observation",),
                    capture_contracts=admitted,
                    admission="direct",
                    subject_binding="exact_claim_subject",
                ),
            )
        ),
    )
    seed_write_vocabulary(
        instance,
        claim_types=(note_ct,),
        capture_contracts=tuple(contracts),
    )
    catalog_lines = ["tag: playbill-source-catalog-v1", "catalog_kind: portable", "entries:"]
    for sid, rel, body in files:
        p = workspace / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
        catalog_lines.extend([f"  - name: {sid}", f"    locator: {rel}"])
    (workspace / ".cruxible").mkdir(parents=True, exist_ok=True)
    (workspace / ".cruxible" / "files.yaml").write_text(
        "\n".join(catalog_lines) + "\n", encoding="utf-8"
    )
    return instance, workspace


def _line_selection_obs(
    workspace: Path, *, rel: str, sid: str, line_no: int, occurrence_count: int = 1
) -> dict[str, Any]:
    """Build a direct WorkingSelectionObservation for one 1-based line (even if duplicated)."""

    raw = (workspace / rel).read_bytes()
    lines = raw.splitlines(keepends=True)
    start = sum(len(item) for item in lines[: line_no - 1])
    selected = lines[line_no - 1]
    end = start + len(selected)
    source_digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    sel_digest = "sha256:" + hashlib.sha256(selected).hexdigest()
    return FileEvidence(
        file=rel,
        lines=(line_no, line_no),
        observation=WorkingSelectionObservation(
            source_id=sid,
            coordinate=WorkingDigestCoordinate(
                source_content_digest=source_digest,
                source_byte_length=len(raw),
            ),
            source_content_base64=source_content_for_observation(raw),
            selected_content_base64=base64.b64encode(selected).decode("ascii"),
            selected_bytes_digest=sel_digest,
            selector=WorkingAnchorWindow(
                anchor=selected.decode("utf-8").strip(),
                start_byte=start,
                end_byte=end,
                observed_occurrence_count=occurrence_count,
                whole=False,
            ),
        ),
    ).model_dump(mode="json")


def test_accepted_difference_ambiguous_citation_in_unchanged_file(tmp_path: Path) -> None:
    """Pins maintainer ruling (Item 3): a file whose hash matches the recorded hash of all
    its live citations has not drifted.

    Accepted difference #1 from a full-byte scan: when an unchanged file contains duplicate
    occurrences of the cited text, a full scan reports ``citation_drifted`` (``ambiguous``),
    whereas the unchanged shortcut keeps the file clean without scanning it.
    """

    instance, workspace = _seed_custom_world(
        tmp_path,
        files=(
            (
                "ws.dup",
                "dup.md",
                "# Header\nDUPLICATE_CITED_LINE\nmiddle\nDUPLICATE_CITED_LINE\n",
            ),
        ),
    )
    res_write = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Cite duplicated line in dup.md.",
                "full_ids": True,
                "sources": [
                    WriteSourceRegistration(
                        source_id="ws.dup",
                        spec=WorkspaceSourceSpec(root="default", path="dup.md"),
                    ).model_dump(mode="json")
                ],
                "changes": [
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-dup",
                        "field": "note",
                        "value": "dup-note",
                        "evidence": _line_selection_obs(
                            workspace, rel="dup.md", sid="ws.dup", line_no=2, occurrence_count=1
                        ),
                    }
                ],
            }
        ),
        caller=caller(),
    )
    assert res_write.status == "accepted", res_write
    now = datetime.now(UTC) + timedelta(minutes=1)
    next_facts.catch_up(instance, now=now)
    now_iso = now.isoformat().replace("+00:00", "Z")

    profile = _ACCESS.model_dump(mode="json")
    with _http_client(instance) as (client, _http):
        _fast_obs, fast_res, _full_obs, full_res = _run_fast_and_full_next(
            client,
            instance.descriptor.instance_id,
            workspace,
            now_iso=now_iso,
            profile=profile,
        )
        assert [
            (i.reason, i.detail.get("drift_state"))
            for i in full_res.items
            if isinstance(i.detail, dict)
        ] == [("citation_drifted", "ambiguous")]
        # Maintainer ruling: hash matches all live citations -> unchanged, not drifted.
        assert fast_res.items == []


def test_accepted_difference_budget_exhausted_note_for_unchanged_file(tmp_path: Path) -> None:
    """Pins maintainer ruling (Item 3): a file whose hash matches the recorded hash of all
    its live citations has not drifted.

    Accepted difference #2 from a full-byte scan: when an unchanged file exceeds the
    coverage scan byte budget, a full scan reports ``citation_source_unobserved`` with a
    budget-exhausted note, whereas the unchanged shortcut skips scanning and keeps it clean.
    """

    instance, workspace = _seed_custom_world(
        tmp_path,
        files=(
            (
                "ws.big",
                "big.md",
                "# Big Doc\n" + ("padding text line for scan budget test\n" * 6) + "TARGET_LINE\n",
            ),
        ),
    )
    obs_ev = observe_evidence(FileEvidence(file="big.md#TARGET_LINE"), workspace=workspace)
    assert obs_ev is not None
    res_write = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Cite target line in big.md.",
                "full_ids": True,
                "sources": [
                    WriteSourceRegistration(
                        source_id="ws.big",
                        spec=WorkspaceSourceSpec(root="default", path="big.md"),
                    ).model_dump(mode="json")
                ],
                "changes": [
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-big",
                        "field": "note",
                        "value": "big-note",
                        "evidence": obs_ev.model_dump(mode="json"),
                    }
                ],
            }
        ),
        caller=caller(),
    )
    assert res_write.status == "accepted", res_write
    now = datetime.now(UTC) + timedelta(minutes=1)
    next_facts.catch_up(instance, now=now)
    now_iso = now.isoformat().replace("+00:00", "Z")
    # Pick max_bytes just above the file length so local file reading succeeds while
    # /coverage/resolve exceeds scan_budget (debit = len(content) + 2 * len(needle)).
    file_len = len((workspace / "big.md").read_bytes())
    tiny_policy = ProjectionProcessingPolicy(max_bytes=file_len + 2)
    profile = _ACCESS.model_dump(mode="json")
    token = _projection_processing_policy.set(tiny_policy)
    try:
        with _http_client(instance) as (client, _http):
            _fast_obs, fast_res, _full_obs, full_res = _run_fast_and_full_next(
                client,
                instance.descriptor.instance_id,
                workspace,
                now_iso=now_iso,
                profile=profile,
            )
            assert [i.reason for i in full_res.items] == ["citation_source_unobserved"]
            # Maintainer ruling: hash matches all live citations -> no budget-exhausted note.
            assert fast_res.items == []
    finally:
        _projection_processing_policy.reset(token)


def test_accepted_difference_skipping_unchanged_frees_scan_budget_for_changed_file(
    tmp_path: Path,
) -> None:
    """Pins maintainer ruling (Item 3, mixed-scan budget): skipping unchanged files may
    free scan budget, so a changed file may be checked more fully than a full scan would.
    Accepted: the result may be more complete, never less.

    With an unchanged file that sorts first (``ws.aaa_unchanged``) under a tight 390-byte
    scan budget, a full scan exhausts budget on the unchanged file and leaves the changed
    file unchecked (``citation_source_unobserved``), whereas the shortcut skips the
    unchanged file and resolves the changed file to a definite result (``citation_drifted``
    / clean). Under a budget where the full scan checks the changed files, the shortcut
    checks them identically (never less).
    """

    instance, workspace = _seed_custom_world(
        tmp_path,
        files=(
            (
                "ws.aaa_unchanged",
                "aaa_unchanged.md",
                "# Unchanged First\n" + ("padding line for tight budget!!\n" * 10) + "AAA_STABLE\n",
            ),
            (
                "ws.bbb_changed",
                "bbb_changed.md",
                "# Changed Second\ncontext padding line\nBBB_ORIGINAL_CLAUSE\n",
            ),
            (
                "ws.ccc_moved",
                "ccc_moved.md",
                "# Moved Third\ncontext padding line\nCCC_MOVED_CLAUSE\n",
            ),
        ),
    )

    def _obs(ev: FileEvidence) -> dict[str, Any]:
        o = observe_evidence(ev, workspace=workspace)
        assert o is not None
        return o.model_dump(mode="json")

    res_write = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed tight-budget mixed workspace with unchanged file sorting first.",
                "full_ids": True,
                "sources": [
                    WriteSourceRegistration(
                        source_id=sid,
                        spec=WorkspaceSourceSpec(root="default", path=rel),
                    ).model_dump(mode="json")
                    for sid, rel in (
                        ("ws.aaa_unchanged", "aaa_unchanged.md"),
                        ("ws.bbb_changed", "bbb_changed.md"),
                        ("ws.ccc_moved", "ccc_moved.md"),
                    )
                ],
                "changes": [
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-budget",
                        "field": "note",
                        "value": "unchanged-first",
                        "evidence": _obs(FileEvidence(file="aaa_unchanged.md#AAA_STABLE")),
                    },
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-budget",
                        "field": "note",
                        "value": "changed-second",
                        "evidence": _obs(FileEvidence(file="bbb_changed.md#BBB_ORIGINAL_CLAUSE")),
                    },
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-budget",
                        "field": "note",
                        "value": "moved-third",
                        "evidence": _obs(FileEvidence(file="ccc_moved.md#CCC_MOVED_CLAUSE")),
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert res_write.status == "accepted", res_write

    # Mutate ws.bbb_changed (drifted) and ws.ccc_moved (moved verbatim -> clean);
    # keep ws.aaa_unchanged untouched. Every file remains under 390 bytes so local
    # reading succeeds on all three while the shared 390-byte scan budget is tight:
    # full scan spends ~371 bytes on ws.aaa_unchanged, leaving < 20 bytes for the
    # changed files, whereas the shortcut skips ws.aaa_unchanged and checks both.
    (workspace / "bbb_changed.md").write_text(
        "# Changed Second\ncontext padding line\nBBB_REWRITTEN_CLAUSE\n", encoding="utf-8"
    )
    (workspace / "ccc_moved.md").write_text(
        "# Moved Third\nextra intro line\ncontext padding line\nCCC_MOVED_CLAUSE\n",
        encoding="utf-8",
    )
    for rel in ("aaa_unchanged.md", "bbb_changed.md", "ccc_moved.md"):
        assert len((workspace / rel).read_bytes()) < 390

    now = datetime.now(UTC) + timedelta(minutes=1)
    next_facts.catch_up(instance, now=now)
    now_iso = now.isoformat().replace("+00:00", "Z")
    profile = _ACCESS.model_dump(mode="json")

    def _source_outcomes(res: Any) -> dict[str, tuple[str, Any]]:
        out: dict[str, tuple[str, Any]] = {}
        for item in res.items:
            if not isinstance(item.detail, dict):
                continue
            sid = item.detail.get("source_id")
            if sid is None and isinstance(item.detail.get("logical_source"), dict):
                sid = item.detail["logical_source"].get("identity")
            if sid is not None:
                out[str(sid)] = (
                    item.reason,
                    item.detail.get("drift_state") or item.detail.get("unobserved_cause"),
                )
        return out

    # 1. Tight 390-byte budget: full scan spends budget on ws.aaa_unchanged and leaves
    #    changed files unchecked; shortcut skips ws.aaa_unchanged and checks both changed
    #    files to definite outcomes (ws.bbb_changed -> drifted, ws.ccc_moved -> clean).
    token = _projection_processing_policy.set(ProjectionProcessingPolicy(max_bytes=390))
    try:
        with _http_client(instance) as (client, _http):
            fast_obs, fast_res, _full_obs, full_res = _run_fast_and_full_next(
                client,
                instance.descriptor.instance_id,
                workspace,
                now_iso=now_iso,
                profile=profile,
            )
            assert any(
                entry.get("source_id") == "ws.aaa_unchanged" and entry.get("unchanged") is True
                for entry in fast_obs["source_observations"]  # type: ignore[index]
            )
            full_outcomes = _source_outcomes(full_res)
            fast_outcomes = _source_outcomes(fast_res)
            assert full_outcomes["ws.bbb_changed"] == (
                "citation_source_unobserved",
                "source_scan_incomplete",
            )
            assert full_outcomes["ws.ccc_moved"] == (
                "citation_source_unobserved",
                "source_scan_incomplete",
            )
            assert fast_outcomes == {
                "ws.bbb_changed": ("citation_drifted", "changed"),
            }
    finally:
        _projection_processing_policy.reset(token)

    # 2. Reverse invariant: when the full scan has budget to check the changed files,
    #    the shortcut is never less checked (identical definite outcomes and digest).
    token = _projection_processing_policy.set(ProjectionProcessingPolicy(max_bytes=4096))
    try:
        with _http_client(instance) as (client, _http):
            _fast_obs, fast_res, _full_obs, full_res = _run_fast_and_full_next(
                client,
                instance.descriptor.instance_id,
                workspace,
                now_iso=now_iso,
                profile=profile,
            )
            assert _source_outcomes(full_res) == {
                "ws.bbb_changed": ("citation_drifted", "changed"),
            }
            assert _source_outcomes(fast_res) == {
                "ws.bbb_changed": ("citation_drifted", "changed"),
            }
            assert fast_res.items == full_res.items
            assert fast_res.result_digest == full_res.result_digest
    finally:
        _projection_processing_policy.reset(token)


def test_mixed_scan_skipping_unchanged_never_reduces_changed_file_checking(
    tmp_path: Path,
) -> None:
    """Skipping unchanged files (including large or restricted ones) must never make a
    changed file less checked than under a full scan."""

    instance, workspace = _seed_custom_world(
        tmp_path,
        files=(
            (
                "ws.unchanged_restricted",
                "unchanged_restricted.md",
                "# Restricted\nSECRET_CLAUSE_STAYS_UNCHANGED\n" + ("pad\n" * 40),
            ),
            (
                "ws.changed_body",
                "changed_body.md",
                "# Body\n\n## Rules\nORIGINAL_RULE_TEXT\n",
            ),
            (
                "ws.changed_ambiguous",
                "changed_ambiguous.md",
                "# Amb\nAMBIGUOUS_AFTER_EDIT\n",
            ),
            (
                "ws.changed_moved",
                "changed_moved.md",
                "# Moved\nMOVED_UNIQUE_TOKEN\n",
            ),
        ),
        restricted_source_ids=frozenset({"ws.unchanged_restricted"}),
    )

    def _obs(ev: FileEvidence | SectionEvidence) -> dict[str, Any]:
        o = observe_evidence(ev, workspace=workspace)
        assert o is not None
        return o.model_dump(mode="json")

    res_write = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed mixed-scan workspace with one restricted unchanged file.",
                "full_ids": True,
                "sources": [
                    WriteSourceRegistration(
                        source_id=sid,
                        spec=WorkspaceSourceSpec(root="default", path=rel),
                    ).model_dump(mode="json")
                    for sid, rel in (
                        ("ws.unchanged_restricted", "unchanged_restricted.md"),
                        ("ws.changed_body", "changed_body.md"),
                        ("ws.changed_ambiguous", "changed_ambiguous.md"),
                        ("ws.changed_moved", "changed_moved.md"),
                    )
                ],
                "changes": [
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-mix",
                        "field": "note",
                        "value": "restricted-unchanged",
                        "evidence": _obs(
                            FileEvidence(
                                file="unchanged_restricted.md#SECRET_CLAUSE_STAYS_UNCHANGED"
                            )
                        ),
                    },
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-mix",
                        "field": "note",
                        "value": "changed-body",
                        "evidence": _obs(
                            SectionEvidence(file="changed_body.md", section=("Body", "Rules"))
                        ),
                    },
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-mix",
                        "field": "note",
                        "value": "changed-ambiguous",
                        "evidence": _obs(
                            FileEvidence(file="changed_ambiguous.md#AMBIGUOUS_AFTER_EDIT")
                        ),
                    },
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-mix",
                        "field": "note",
                        "value": "changed-moved",
                        "evidence": _obs(FileEvidence(file="changed_moved.md#MOVED_UNIQUE_TOKEN")),
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert res_write.status == "accepted", res_write

    # Mutate only the three changed files; keep ws.unchanged_restricted untouched.
    (workspace / "changed_body.md").write_text(
        "# Body\n\n## Rules\nMODIFIED_RULE_TEXT_LONGER\n", encoding="utf-8"
    )
    (workspace / "changed_ambiguous.md").write_text(
        "# Amb\nAMBIGUOUS_AFTER_EDIT\nextra\nAMBIGUOUS_AFTER_EDIT\n", encoding="utf-8"
    )
    (workspace / "changed_moved.md").write_text(
        "# Moved\n" + ("header line\n" * 6) + "MOVED_UNIQUE_TOKEN\n", encoding="utf-8"
    )

    now = datetime.now(UTC) + timedelta(minutes=1)
    next_facts.catch_up(instance, now=now)
    now_iso = now.isoformat().replace("+00:00", "Z")
    restricted_profile = CoverageAccessProfile(
        profile_id="test-next-restricted",
        permitted_access_classes=("instance", "public", "restricted"),
    ).model_dump(mode="json")

    with _http_client(instance) as (client, _http):
        _fast_obs, fast_res, _full_obs, full_res = _run_fast_and_full_next(
            client,
            instance.descriptor.instance_id,
            workspace,
            now_iso=now_iso,
            profile=restricted_profile,
        )
        assert fast_res.items == full_res.items
        assert fast_res.result_digest == full_res.result_digest
        drifted = {
            i.detail["logical_source"]["identity"]: i.detail["drift_state"]
            for i in fast_res.items
            if i.reason == "citation_drifted" and isinstance(i.detail, dict)
        }
        assert drifted == {
            "ws.changed_body": "changed",
            "ws.changed_ambiguous": "ambiguous",
        }


def test_list_sources_rejects_incompatible_selectors(tmp_path: Path) -> None:
    """GET /sources rejects incompatible selector combinations with a named repair."""

    world = _seed_workspace_world(tmp_path, mutate=False)
    instance = world["instance"]
    inst_id = instance.descriptor.instance_id

    with _http_client(instance) as (client, _http):
        bad_cases: list[dict[str, Any]] = [
            {"ref": f"{KIND}/wi-1", "source_id": "ws.unchanged_whole"},
            {"ref": f"{KIND}/wi-1", "source_ids": ["ws.unchanged_whole"]},
            {"ref": f"{KIND}/wi-1", "path": "unchanged_whole.md"},
            {"ref": f"{KIND}/wi-1", "cited_only": True},
            {"ref": f"{KIND}/wi-1", "root": "default"},
            {"source_id": "ws.unchanged_whole", "source_ids": ["ws.unchanged_whole"]},
            {"source_id": "ws.unchanged_whole", "path": "unchanged_whole.md"},
            {"source_id": "ws.unchanged_whole", "cited_only": True},
            {"source_ids": ["ws.unchanged_whole"], "root": "default"},
            {"path": "unchanged_whole.md", "cited_only": True},
        ]
        for kwargs in bad_cases:
            with pytest.raises(ReadRefusalError) as exc_info:
                client.list_sources(inst_id, **kwargs)
            assert exc_info.value.error_code == "cruxible.sources.selector_conflict", kwargs
            assert exc_info.value.repair_line, kwargs

        # Compatible selector combination: path + root still succeeds.
        ok = client.list_sources(
            inst_id,
            root="default",
            path="unchanged_whole.md",
            include_citation_digests=True,
        )
        assert [item.source.source_id for item in ok.items] == ["ws.unchanged_whole"]
        assert ok.citation_source_digests is not None
        assert set(ok.citation_source_digests.keys()) == {"ws.unchanged_whole"}


def test_list_sources_citation_digests_paged_205_sources_and_many_citations_of_one_source(
    tmp_path: Path,
) -> None:
    """Digest listing works page-by-page over 205 sources (limit=200 -> 2 pages) and
    handles 50+ citations of one source (unique digest vs multi-version)."""

    n_sources = 205
    files = tuple(
        (
            f"ws.src_{idx:03d}",
            f"files/src_{idx:03d}.md",
            f"# Source {idx:03d}\nTOKEN_{idx:03d}_V1\n",
        )
        for idx in range(n_sources)
    )
    instance, workspace = _seed_custom_world(tmp_path, files=files)
    inst_id = instance.descriptor.instance_id

    # Register all 205 sources and add 1 citation per source PLUS 49 extra citations to ws.src_000
    # (50 live citations to ws.src_000 at v1).
    source_regs = [
        WriteSourceRegistration(
            source_id=sid,
            spec=WorkspaceSourceSpec(root="default", path=rel),
        ).model_dump(mode="json")
        for sid, rel, _body in files
    ]
    changes: list[dict[str, Any]] = []
    for idx, (sid, rel, _body) in enumerate(files):
        ev = observe_evidence(FileEvidence(file=f"{rel}#TOKEN_{idx:03d}_V1"), workspace=workspace)
        assert ev is not None
        changes.append(
            {
                "op": "add",
                "subject": f"{KIND}/wi-{idx:03d}",
                "field": "note",
                "value": f"note-{idx:03d}",
                "evidence": ev.model_dump(mode="json"),
            }
        )
    ev0 = observe_evidence(FileEvidence(file="files/src_000.md#TOKEN_000_V1"), workspace=workspace)
    assert ev0 is not None
    ev0_dump = ev0.model_dump(mode="json")
    for extra in range(1, 50):
        changes.append(
            {
                "op": "add",
                "subject": f"{KIND}/wi-000",
                "field": "note",
                "value": f"extra-note-{extra:02d}",
                "evidence": ev0_dump,
            }
        )

    res_write = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Register 205 workspace sources and 50 citations of ws.src_000.",
                "full_ids": True,
                "sources": source_regs,
                "changes": changes,
            }
        ),
        caller=caller(),
    )
    assert res_write.status == "accepted", res_write
    now = datetime.now(UTC) + timedelta(minutes=1)
    next_facts.catch_up(instance, now=now)
    now_iso = now.isoformat().replace("+00:00", "Z")

    cov_requests: list[dict[str, Any]] = []
    profile = _ACCESS.model_dump(mode="json")
    with _http_client(instance, cov_requests=cov_requests) as (client, _http):
        # Page 1 and Page 2 must each return ONLY that page's workspace digests.
        p1 = client.list_sources(
            inst_id,
            source_class="workspace",
            cited_only=True,
            include_citation_digests=True,
            limit=200,
        )
        assert len(p1.items) == 200
        assert p1.next_cursor is not None
        assert p1.citation_source_digests is not None
        p1_ids = {item.source.source_id for item in p1.items}
        assert set(p1.citation_source_digests.keys()) == p1_ids
        assert "ws.src_000" in p1.citation_source_digests

        p2 = client.list_sources(
            inst_id,
            source_class="workspace",
            cited_only=True,
            include_citation_digests=True,
            after=p1.next_cursor,
            limit=200,
            at=p1.git_oid,
        )
        assert len(p2.items) == 5
        assert p2.next_cursor is None
        assert p2.citation_source_digests is not None
        p2_ids = {item.source.source_id for item in p2.items}
        assert p1_ids.isdisjoint(p2_ids)
        assert set(p2.citation_source_digests.keys()) == p2_ids

        # Full observe_next_workspace_with_coverage merges both pages -> 0 /coverage/resolve!
        fast_obs, fast_res = _run_next_scan(
            client, inst_id, workspace, now_iso=now_iso, profile=profile
        )
        assert len(cov_requests) == 0
        assert len(fast_obs["source_observations"]) == n_sources  # type: ignore[arg-type]
        assert fast_res.items == []

        # Now mutate ws.src_000 and add 1 live citation at v2 (50 at v1 + 1 at v2 = 51 total).
        (workspace / "files" / "src_000.md").write_text(
            "# Source 000\nTOKEN_000_V2\n", encoding="utf-8"
        )
        ev0_v2 = observe_evidence(
            FileEvidence(file="files/src_000.md#TOKEN_000_V2"), workspace=workspace
        )
        assert ev0_v2 is not None
        res_v2 = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {
                    "because": "Add 51st citation to ws.src_000 at v2.",
                    "full_ids": True,
                    "changes": [
                        {
                            "op": "add",
                            "subject": f"{KIND}/wi-000",
                            "field": "note",
                            "value": "v2-note",
                            "evidence": ev0_v2.model_dump(mode="json"),
                        }
                    ],
                }
            ),
            caller=caller(),
        )
        assert res_v2.status == "accepted", res_v2
        now2 = now + timedelta(minutes=1)
        next_facts.catch_up(instance, now=now2)
        now2_iso = now2.isoformat().replace("+00:00", "Z")

        p1_after = client.list_sources(
            inst_id,
            source_class="workspace",
            cited_only=True,
            include_citation_digests=True,
            limit=200,
        )
        assert p1_after.citation_source_digests is not None
        assert "ws.src_000" not in p1_after.citation_source_digests
        assert len(p1_after.citation_source_digests) == 199

        cov_requests.clear()
        _fast_obs2, fast_res2 = _run_next_scan(
            client, inst_id, workspace, now_iso=now2_iso, profile=profile
        )
        assert len(cov_requests) == 1
        drifted_sources = {
            i.detail["logical_source"]["identity"]
            for i in fast_res2.items
            if i.reason == "citation_drifted" and isinstance(i.detail, dict)
        }
        assert drifted_sources == {"ws.src_000"}


def test_list_sources_citation_digests_excludes_non_workspace_and_restricted_sources(
    tmp_path: Path,
) -> None:
    """Prove no remote, snapshot, or restricted (C14) source appears in citation_source_digests."""

    from cruxible_client.contracts.sources import SourceCaptureAdmissionRequest

    snap_bytes = b"# Snapshot\nSNAPSHOT_CONTENT_V1\n"
    snap_digest = "sha256:" + hashlib.sha256(snap_bytes).hexdigest()
    rem_contract = foreign_source_capture_contract("rem.feed")
    snap_contract = snapshot_source_capture_contract("snap.v1")

    instance, workspace = _seed_custom_world(
        tmp_path,
        files=(
            ("ws.open", "open.md", "# Open\nOPEN_WORKSPACE_TOKEN\n"),
            ("ws.restricted", "restricted.md", "# Restricted\nRESTRICTED_WORKSPACE_TOKEN\n"),
        ),
        restricted_source_ids=frozenset({"ws.restricted"}),
        extra_contracts=(rem_contract, snap_contract),
    )
    inst_id = instance.descriptor.instance_id

    # Store snapshot body in CAS so SnapshotSourceSpec registration succeeds.
    store = instance.body_store()
    store.store(snap_bytes)

    # Register workspace (open + restricted), remote, and snapshot sources.
    reg_res = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Register open, restricted, remote, and snapshot sources.",
                "full_ids": True,
                "sources": [
                    WriteSourceRegistration(
                        source_id="ws.open",
                        spec=WorkspaceSourceSpec(root="default", path="open.md"),
                    ).model_dump(mode="json"),
                    WriteSourceRegistration(
                        source_id="ws.restricted",
                        spec=WorkspaceSourceSpec(root="default", path="restricted.md"),
                    ).model_dump(mode="json"),
                    WriteSourceRegistration(
                        source_id="rem.feed",
                        spec=RemoteSourceSpec(uri="https://example.invalid/feed.json"),
                    ).model_dump(mode="json"),
                    WriteSourceRegistration(
                        source_id="snap.v1",
                        spec=SnapshotSourceSpec(
                            body_digest=snap_digest,
                            byte_length=len(snap_bytes),
                            label="snap-v1",
                        ),
                    ).model_dump(mode="json"),
                ],
                "changes": [],
            }
        ),
        caller=caller(),
    )
    assert reg_res.status == "accepted", reg_res

    # Admit captures for remote and snapshot sources, then cite all 4 sources on live Claims.
    from cruxible_core.server.actor_identity import local_operator_actor_context

    actor_ctx = local_operator_actor_context()
    rem_adm = service_admit_source_capture(
        instance,
        "rem.feed",
        SourceCaptureAdmissionRequest(
            capture_contract=rem_contract.identity.name,
            content_base64=base64.b64encode(b"remote payload v1").decode("ascii"),
        ),
        actor_context=actor_ctx,
        evaluation_time=datetime.now(UTC),
        can_read_restricted=True,
    )
    snap_adm = service_admit_source_capture(
        instance,
        "snap.v1",
        SourceCaptureAdmissionRequest(
            capture_contract=snap_contract.identity.name,
            content_base64=base64.b64encode(snap_bytes).decode("ascii"),
        ),
        actor_context=actor_ctx,
        evaluation_time=datetime.now(UTC),
        can_read_restricted=True,
    )
    ev_open = observe_evidence(
        FileEvidence(file="open.md#OPEN_WORKSPACE_TOKEN"), workspace=workspace
    )
    ev_restricted = observe_evidence(
        FileEvidence(file="restricted.md#RESTRICTED_WORKSPACE_TOKEN"), workspace=workspace
    )
    assert ev_open is not None and ev_restricted is not None

    cite_res = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Cite open workspace, restricted workspace, remote, and snapshot.",
                "full_ids": True,
                "changes": [
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-auth",
                        "field": "note",
                        "value": "open-note",
                        "evidence": ev_open.model_dump(mode="json"),
                    },
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-auth",
                        "field": "note",
                        "value": "restricted-note",
                        "evidence": ev_restricted.model_dump(mode="json"),
                    },
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-auth",
                        "field": "note",
                        "value": "remote-note",
                        "evidence": CaptureEvidence(capture=rem_adm.capture_digest).model_dump(
                            mode="json"
                        ),
                    },
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-auth",
                        "field": "note",
                        "value": "snapshot-note",
                        "evidence": CaptureEvidence(capture=snap_adm.capture_digest).model_dump(
                            mode="json"
                        ),
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert cite_res.status == "accepted", cite_res
    now = datetime.now(UTC) + timedelta(minutes=1)
    next_facts.catch_up(instance, now=now)

    # Direct facts check: served_cited_source_digests excludes remote and snapshot sources.
    coord = instance.accepted_coordinate()
    direct = next_facts.served_cited_source_digests(
        instance,
        coordinate=coord,
        source_ids=("ws.open", "ws.restricted", "rem.feed", "snap.v1"),
    )
    assert direct is not None
    assert set(direct.keys()) == {"ws.open", "ws.restricted"}
    assert "rem.feed" not in direct
    assert "snap.v1" not in direct

    with _http_client(instance) as (client, http):
        # 1. Admin / governed_write caller (holds cruxible_body_read_restricted):
        #    sees workspace sources only (never remote or snapshot).
        admin_all = client.list_sources(
            inst_id,
            source_class=None,
            cited_only=True,
            include_citation_digests=True,
        )
        assert admin_all.citation_source_digests is not None
        assert set(admin_all.citation_source_digests.keys()) == {"ws.open", "ws.restricted"}
        assert "rem.feed" not in admin_all.citation_source_digests
        assert "snap.v1" not in admin_all.citation_source_digests

        # Non-workspace class queries return empty digests.
        rem_page = client.list_sources(
            inst_id, source_class="remote", include_citation_digests=True
        )
        assert rem_page.citation_source_digests == {}
        snap_page = client.list_sources(
            inst_id, source_class="snapshot", include_citation_digests=True
        )
        assert snap_page.citation_source_digests == {}

        # 2. READ_ONLY caller (lacks cruxible_body_read_restricted):
        #    must NOT receive ws.restricted, rem.feed, or snap.v1!
        ro_resp = http.get(
            f"/api/v1/{inst_id}/sources",
            params={
                "cited_only": "true",
                "include_citation_digests": "true",
            },
            headers={"X-Cruxible-Effective-Permission-Mode": "read_only"},
        )
        assert ro_resp.status_code == 200, ro_resp.text
        ro_digests = ro_resp.json().get("citation_source_digests")
        assert isinstance(ro_digests, dict)
        assert set(ro_digests.keys()) == {"ws.open"}
        assert "ws.restricted" not in ro_digests
        assert "rem.feed" not in ro_digests
        assert "snap.v1" not in ro_digests


@pytest.mark.parametrize(
    ("module", "function"),
    [
        ("packages/cruxible-client/src/cruxible_client/authoring/sdk.py", "next"),
        ("src/cruxible_core/cli/commands/read_commands.py", "_next_at_scanned_coordinate"),
        ("src/cruxible_core/cli/commands/hook.py", "read_attention"),
        ("src/cruxible_core/mcp/handlers.py", "handle_playbill_next"),
    ],
)
def test_every_next_surface_enables_the_unchanged_shortcut(module: str, function: str) -> None:
    """The scan is full unless asked, so each ``next`` surface must ask for the shortcut."""

    tree = ast.parse((REPO_ROOT / module).read_text(encoding="utf-8"))
    bodies = [
        ast.unparse(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == function
    ]
    assert any(
        "allow_unchanged_shortcut=True" in body or "'allow_unchanged_shortcut': True" in body
        for body in bodies
    )
