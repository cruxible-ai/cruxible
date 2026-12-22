"""Tests for Item 3: fast full ``next`` via hash-compared unchanged source observations."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

from cruxible_client.authoring.selectors import source_content_for_observation
from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage
from cruxible_client.authoring.write_evidence import observe_evidence
from cruxible_client.contracts.authoring.models import (
    WorkingAnchorWindow,
    WorkingDigestCoordinate,
    WorkingSelectionObservation,
)
from cruxible_client.contracts.captures import foreign_source_capture_contract
from cruxible_client.contracts.policies import (
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
)
from cruxible_client.contracts.sources import WorkspaceSourceSpec
from cruxible_client.contracts.write import (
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

    with (
        patch.object(playbill_api, "get_playbill_manager", return_value=_fake_manager(instance)),
        patch.object(playbill_routes, "resolve_server_instance_id", side_effect=lambda x: x),
    ):
        app = create_app()
        with TestClient(app) as http:
            orig_post = http.post

            def recording_post(url: str, *args: Any, **kwargs: Any) -> Any:
                if url.endswith("/coverage/resolve") and "json" in kwargs:
                    cov_requests.append(kwargs["json"])
                elif url.endswith("/next") and "json" in kwargs:
                    next_requests.append(kwargs["json"])
                return orig_post(url, *args, **kwargs)

            http.post = recording_post  # type: ignore[method-assign]
            client = CruxibleClient(base_url="http://testserver")
            client._client = http  # type: ignore[assignment]
            profile = _ACCESS.model_dump(mode="json")

            # 1. Fast path (default allow_unchanged_shortcut=True).
            fast_obs, fast_coord = observe_next_workspace_with_coverage(
                client,
                instance.descriptor.instance_id,
                workspace,
                access_profile=profile,
            )
            fast_res = client.next(
                instance.descriptor.instance_id,
                evaluation_time=now_iso,
                access_profile=profile,
                at=fast_coord,
                workspace_observation=fast_obs,
                full_ids=True,
            )

            # Assert ONLY changed, moved-text, and multi-version files went to /coverage/resolve.
            assert len(cov_requests) == 1
            sent_to_cov = sorted(
                obs["source"]["identity"] for obs in cov_requests[0]["observations"]
            )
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
            full_obs, full_coord = observe_next_workspace_with_coverage(
                client,
                instance.descriptor.instance_id,
                workspace,
                access_profile=profile,
                allow_unchanged_shortcut=False,
            )
            full_res = client.next(
                instance.descriptor.instance_id,
                evaluation_time=now_iso,
                access_profile=profile,
                at=full_coord,
                workspace_observation=full_obs,
                full_ids=True,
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
    cov_calls = 0

    with (
        patch.object(playbill_api, "get_playbill_manager", return_value=_fake_manager(instance)),
        patch.object(playbill_routes, "resolve_server_instance_id", side_effect=lambda x: x),
    ):
        app = create_app()
        with TestClient(app) as http:
            orig_post = http.post

            def counting_post(url: str, *args: Any, **kwargs: Any) -> Any:
                nonlocal cov_calls
                if url.endswith("/coverage/resolve"):
                    cov_calls += 1
                return orig_post(url, *args, **kwargs)

            http.post = counting_post  # type: ignore[method-assign]
            client = CruxibleClient(base_url="http://testserver")
            client._client = http  # type: ignore[assignment]
            profile = _ACCESS.model_dump(mode="json")

            fast_obs, fast_coord = observe_next_workspace_with_coverage(
                client,
                instance.descriptor.instance_id,
                workspace,
                access_profile=profile,
            )
            assert cov_calls == 0
            assert len(fast_obs["source_observations"]) == len(_FILES)  # type: ignore[arg-type]
            assert all(item.get("unchanged") is True for item in fast_obs["source_observations"])  # type: ignore[union-attr]
            fast_res = client.next(
                instance.descriptor.instance_id,
                evaluation_time=now_iso,
                access_profile=profile,
                at=fast_coord,
                workspace_observation=fast_obs,
                full_ids=True,
            )
            full_obs, full_coord = observe_next_workspace_with_coverage(
                client,
                instance.descriptor.instance_id,
                workspace,
                access_profile=profile,
                allow_unchanged_shortcut=False,
            )
            assert cov_calls == 1
            full_res = client.next(
                instance.descriptor.instance_id,
                evaluation_time=now_iso,
                access_profile=profile,
                at=full_coord,
                workspace_observation=full_obs,
                full_ids=True,
            )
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

    with (
        patch.object(playbill_api, "get_playbill_manager", return_value=_fake_manager(instance)),
        patch.object(playbill_routes, "resolve_server_instance_id", side_effect=lambda x: x),
    ):
        app = create_app()
        with TestClient(app) as http:
            client = CruxibleClient(base_url="http://testserver")
            client._client = http  # type: ignore[assignment]
            profile = _ACCESS.model_dump(mode="json")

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

            with patch.object(
                client, "_list_sources_raw_json", side_effect=older_daemon_list_sources
            ):
                obs, coord = observe_next_workspace_with_coverage(
                    client,
                    instance.descriptor.instance_id,
                    workspace,
                    access_profile=profile,
                )
            # Client fell back to full scan and omitted `unchanged` on the wire!
            assert len(obs["source_observations"]) == len(_FILES)  # type: ignore[arg-type]
            assert all("unchanged" not in item for item in obs["source_observations"])  # type: ignore[union-attr]
            res = client.next(
                instance.descriptor.instance_id,
                evaluation_time=now_iso,
                access_profile=profile,
                at=coord,
                workspace_observation=obs,
                full_ids=True,
            )
            assert res.items == []
            assert json.dumps(obs)  # serializable without unknown fields
