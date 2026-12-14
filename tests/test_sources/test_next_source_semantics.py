"""Slice 3 tests: Cloud/headless `next` observation semantics and incremental snapshot drift."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from tests.core_support._write_support import KIND
from tests.test_sources.test_snapshot_evidence_and_uploads import _seed_family_admitting_world

from cruxible_client.contracts.authoring.models import (
    WorkingAnchorWindow,
    WorkingDigestCoordinate,
    WorkingSelectionObservation,
)
from cruxible_client.contracts.snapshot_selectors import select_snapshot_observation
from cruxible_client.contracts.sources import (
    RemoteSourceSpec,
    SnapshotSourceSpec,
    WorkspaceSourceSpec,
)
from cruxible_client.contracts.write import (
    FileEvidence,
    SetChange,
    SnapshotEvidence,
    WriteRequest,
    WriteSourceRegistration,
)
from cruxible_core.consumers.next import facts, rows
from cruxible_core.coverage.contracts import CoverageAccessProfile
from cruxible_core.proposals.proposals import AuthenticatedActor
from cruxible_core.service.authoring.write_verbs import WriteCaller, service_playbill_write
from cruxible_core.service.discovery import next as next_module
from cruxible_core.service.discovery.next import (
    NextRequest,
    NextWorkspaceObservation,
    service_playbill_next,
)
from cruxible_core.storage.cas import BodyAccessContext

_EVAL_TIME = datetime(2026, 12, 2, 18, 0, 0, tzinfo=UTC)
_ACCESS = BodyAccessContext(principal_id="owner", can_read_body=True)


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _caller(_keys: Any) -> WriteCaller:
    return WriteCaller(
        actor=AuthenticatedActor(actor_id="owner"),
        may_approve=True,
        may_activate=True,
    )


def _file_obs(source_id: str, content: bytes, anchor: str) -> FileEvidence:
    encoded = anchor.encode("utf-8")
    start = content.index(encoded)
    end = start + len(encoded)
    return FileEvidence(
        file=f"{source_id}#{anchor}",
        observation=WorkingSelectionObservation(
            source_id=source_id,
            coordinate=WorkingDigestCoordinate(
                source_content_digest=_sha256(content),
                source_byte_length=len(content),
            ),
            selected_content_base64=base64.b64encode(encoded).decode("ascii"),
            selected_bytes_digest=_sha256(encoded),
            selector=WorkingAnchorWindow(
                anchor=anchor,
                start_byte=start,
                end_byte=end,
                observed_occurrence_count=1,
            ),
        ),
    )


def _register_and_write_snapshot(
    instance: Any,
    keys: dict[str, Any],
    *,
    source_id: str,
    content: bytes,
    label: str,
    replace: bool = False,
    changes: tuple[SetChange, ...] = (),
    because: str = "record snapshot evidence",
) -> Any:
    stored = instance.body_store().store(content)
    assert stored.digest == _sha256(content)
    request = WriteRequest(
        changes=changes,
        sources=(
            WriteSourceRegistration(
                source_id=source_id,
                spec=SnapshotSourceSpec(
                    body_digest=stored.digest,
                    byte_length=len(content),
                    label=label,
                ),
                replace=replace,
            ),
        ),
        because=because,
    )
    outcome = service_playbill_write(
        instance,
        request=request,
        caller=_caller(keys),
    )
    assert outcome.status == "accepted", outcome
    return outcome


def _assert_warm_matches_oracle(
    instance: Any,
    *,
    workspace_observation: NextWorkspaceObservation | None = None,
) -> Any:
    """Assert incremental Layer 2 served `next` matches the full oracle fold byte-for-byte."""

    facts.catch_up(instance, now=_EVAL_TIME)
    request = NextRequest(
        evaluation_time=_EVAL_TIME,
        access_profile=CoverageAccessProfile(
            profile_id="instance", permitted_access_classes=("instance",)
        ),
        workspace_observation=workspace_observation,
    )
    with patch.object(
        next_module, "_oracle_claim_rows", side_effect=AssertionError("expected served rows")
    ):
        warm = service_playbill_next(instance, request=request)
    with patch.object(facts, "served_claim_rows", return_value=None):
        oracle = service_playbill_next(instance, request=request)
    assert warm.model_dump(mode="json") == oracle.model_dump(mode="json")
    return warm


def test_static_snapshot_and_remote_sources_never_emit_citation_source_unobserved(
    tmp_path: Path,
) -> None:
    instance, keys = _seed_family_admitting_world(tmp_path)
    snap_bytes = b"# Ruling\n\nSnapshot fact alpha.\n"
    remote_bytes = b"# Remote\n\nRemote fact beta.\n"
    snap_stored = instance.body_store().store(snap_bytes)

    snap_obs = select_snapshot_observation(
        snap_bytes, source_id="snap-ruling", anchor="Snapshot fact alpha."
    )
    outcome = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=(
                SetChange(
                    subject=f"{KIND}/item-snap",
                    field="title",
                    value="Snapshot Title",
                    evidence=SnapshotEvidence(source_id="snap-ruling", observation=snap_obs),
                ),
                SetChange(
                    subject=f"{KIND}/item-remote",
                    field="title",
                    value="Remote Title",
                    evidence=_file_obs("remote-spec", remote_bytes, "Remote fact beta."),
                ),
            ),
            sources=(
                WriteSourceRegistration(
                    source_id="snap-ruling",
                    spec=SnapshotSourceSpec(
                        body_digest=snap_stored.digest,
                        byte_length=len(snap_bytes),
                        label="ruling.md",
                    ),
                ),
                WriteSourceRegistration(
                    source_id="remote-spec",
                    spec=RemoteSourceSpec(
                        uri="https://docs.example.com/spec",
                        provider="web.fetch",
                    ),
                ),
            ),
            because="seed snapshot and remote cited claims",
        ),
        caller=_caller(keys),
    )
    assert outcome.status == "accepted", outcome

    for obs in (
        None,
        NextWorkspaceObservation(source_observations=()),
        NextWorkspaceObservation(source_observations=(), observed_roots=("default",)),
        NextWorkspaceObservation(source_observations=(), observed_roots=()),
    ):
        result = _assert_warm_matches_oracle(instance, workspace_observation=obs)
        reasons = [item.reason for item in result.items]
        assert "citation_source_unobserved" not in reasons, (obs, result.items)
        assert "citation_drifted" not in reasons, (obs, result.items)
        assert result.status.unobserved_roots == ()


def test_observed_roots_reports_missing_in_observed_root_as_gone_and_unattached_roots_once(
    tmp_path: Path,
) -> None:
    instance, keys = _seed_family_admitting_world(tmp_path)
    local_bytes = b"# Local\n\nLocal anchor text.\n"
    partner_bytes = b"# Partner\n\nPartner anchor one.\nPartner anchor two.\n"

    outcome = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=(
                SetChange(
                    subject=f"{KIND}/local-claim",
                    field="title",
                    value="Local Claim",
                    evidence=_file_obs("ws-local", local_bytes, "Local anchor text."),
                ),
                SetChange(
                    subject=f"{KIND}/partner-claim-1",
                    field="title",
                    value="Partner Claim One",
                    evidence=_file_obs("ws-partner", partner_bytes, "Partner anchor one."),
                ),
                SetChange(
                    subject=f"{KIND}/partner-claim-2",
                    field="title",
                    value="Partner Claim Two",
                    evidence=_file_obs("ws-partner", partner_bytes, "Partner anchor two."),
                ),
            ),
            sources=(
                WriteSourceRegistration(
                    source_id="ws-local",
                    spec=WorkspaceSourceSpec(root="default", path="docs/local.md"),
                ),
                WriteSourceRegistration(
                    source_id="ws-partner",
                    spec=WorkspaceSourceSpec(root="partner-repo", path="sla.md"),
                ),
            ),
            because="seed multi-root workspace citations",
        ),
        caller=_caller(keys),
    )
    assert outcome.status == "accepted", outcome

    # Local checkout observes only "default", and docs/local.md was deleted (absent):
    # - ws-local (in observed root "default") -> citation_drifted(drift_state="gone")
    # - ws-partner (2 Claims under unattached root "partner-repo") -> reported ONCE in
    #   status.unobserved_roots, ZERO citation_source_unobserved rows!
    local_result = _assert_warm_matches_oracle(
        instance,
        workspace_observation=NextWorkspaceObservation(
            source_observations=(),
            observed_roots=("default",),
        ),
    )
    assert local_result.status.unobserved_roots == ("partner-repo",)
    assert [i for i in local_result.items if i.reason == "citation_source_unobserved"] == []
    drifted = [i for i in local_result.items if i.reason == "citation_drifted"]
    assert len(drifted) == 1
    assert drifted[0].detail["drift_state"] == "gone"
    assert drifted[0].detail["logical_source"]["identity"] == "ws-local"

    # Headless/Cloud caller with observed_roots=(): both roots reported once, zero per-claim noise
    headless_result = _assert_warm_matches_oracle(
        instance,
        workspace_observation=NextWorkspaceObservation(
            source_observations=(),
            observed_roots=(),
        ),
    )
    assert headless_result.status.unobserved_roots == ("default", "partner-repo")
    assert [i for i in headless_result.items if i.reason == "citation_source_unobserved"] == []
    assert [i for i in headless_result.items if i.reason == "citation_drifted"] == []


def test_snapshot_replace_drift_semantics_and_unrelated_generation_refresh(
    tmp_path: Path,
) -> None:
    instance, keys = _seed_family_admitting_world(tmp_path)
    md_v1 = (
        b"# Spec\n\n"
        b"Anchor stay unique.\n"
        b"Anchor will duplicate.\n"
        b"Anchor will disappear.\n\n"
        b"## Exceptions\n\n"
        b"Emergency hotfix allowed.\n"
    )
    pdf_v1 = b"%PDF-1.7\n\x00\xff\xfe v1 binary bytes"

    obs_stay = select_snapshot_observation(md_v1, source_id="spec-md", anchor="Anchor stay unique.")
    obs_dup = select_snapshot_observation(md_v1, source_id="spec-md", lines=(4, 4))
    obs_gone = select_snapshot_observation(
        md_v1, source_id="spec-md", anchor="Anchor will disappear."
    )
    obs_sec = select_snapshot_observation(
        md_v1, source_id="spec-md", section=("Spec", "Exceptions")
    )
    obs_whole = select_snapshot_observation(md_v1, source_id="spec-md", whole=True)
    obs_pdf = select_snapshot_observation(pdf_v1, source_id="spec-pdf", whole=True)

    _register_and_write_snapshot(
        instance,
        keys,
        source_id="spec-md",
        content=md_v1,
        label="spec.md",
        changes=(
            SetChange(
                subject=f"{KIND}/c-stay",
                field="title",
                value="Stay",
                evidence=SnapshotEvidence(source_id="spec-md", observation=obs_stay),
            ),
            SetChange(
                subject=f"{KIND}/c-dup",
                field="title",
                value="Dup",
                evidence=SnapshotEvidence(source_id="spec-md", observation=obs_dup),
            ),
            SetChange(
                subject=f"{KIND}/c-gone",
                field="title",
                value="Gone",
                evidence=SnapshotEvidence(source_id="spec-md", observation=obs_gone),
            ),
            SetChange(
                subject=f"{KIND}/c-sec",
                field="title",
                value="Sec",
                evidence=SnapshotEvidence(source_id="spec-md", observation=obs_sec),
            ),
            SetChange(
                subject=f"{KIND}/c-whole",
                field="title",
                value="Whole",
                evidence=SnapshotEvidence(source_id="spec-md", observation=obs_whole),
            ),
        ),
        because="bind five snapshot claims to spec-md v1",
    )
    _register_and_write_snapshot(
        instance,
        keys,
        source_id="spec-pdf",
        content=pdf_v1,
        label="spec.pdf",
        changes=(
            SetChange(
                subject=f"{KIND}/c-pdf",
                field="title",
                value="PDF",
                evidence=SnapshotEvidence(source_id="spec-pdf", observation=obs_pdf),
            ),
        ),
        because="bind binary snapshot claim to spec-pdf v1",
    )

    clean = _assert_warm_matches_oracle(instance)
    assert [i for i in clean.items if i.reason == "citation_drifted"] == []

    # Step 1: Append unrelated appendix -> ONLY whole-file drifts; anchors/lines/section intact
    md_v2 = md_v1 + b"\n## Appendix\n\nExtra non-breaking notes.\n"
    _register_and_write_snapshot(
        instance,
        keys,
        source_id="spec-md",
        content=md_v2,
        label="spec.md",
        replace=True,
        because="append appendix to spec-md",
    )
    after_v2 = _assert_warm_matches_oracle(instance)
    v2_drifted = [i for i in after_v2.items if i.reason == "citation_drifted"]
    assert len(v2_drifted) == 1
    assert v2_drifted[0].detail["drift_state"] == "changed"
    assert f"subjects/{KIND}/c-whole.json" in v2_drifted[0].related_identities

    # Step 2: Duplicate line 4, delete line 5, edit Exceptions body; keep line 3 unique intact
    md_v3 = (
        b"# Spec\n\n"
        b"Anchor stay unique.\n"
        b"Anchor will duplicate.\n"
        b"Anchor will duplicate.\n\n"
        b"## Exceptions\n\n"
        b"Emergency hotfix requires VP signoff.\n"
    )
    _register_and_write_snapshot(
        instance,
        keys,
        source_id="spec-md",
        content=md_v3,
        label="spec.md",
        replace=True,
        because="update spec-md with ambiguous/gone/changed passages",
    )
    after_v3 = _assert_warm_matches_oracle(instance)
    by_subject: dict[str, str] = {}
    for item in after_v3.items:
        if item.reason == "citation_drifted":
            subj = next(r for r in item.related_identities if r.startswith("subjects/"))
            by_subject[subj] = str(item.detail["drift_state"])
    assert by_subject == {
        f"subjects/{KIND}/c-dup.json": "ambiguous",
        f"subjects/{KIND}/c-gone.json": "gone",
        f"subjects/{KIND}/c-sec.json": "changed",
        f"subjects/{KIND}/c-whole.json": "changed",
    }

    # Step 3: Land an UNRELATED write; assert spec-md is NOT re-derived, yet warm == oracle!
    unrelated_bytes = b"Unrelated note.\n"
    unrelated_obs = select_snapshot_observation(
        unrelated_bytes, source_id="unrelated-snap", whole=True
    )
    _register_and_write_snapshot(
        instance,
        keys,
        source_id="unrelated-snap",
        content=unrelated_bytes,
        label="unrelated.txt",
        changes=(
            SetChange(
                subject=f"{KIND}/c-unrelated",
                field="title",
                value="Unrelated",
                evidence=SnapshotEvidence(source_id="unrelated-snap", observation=unrelated_obs),
            ),
        ),
        because="advance generation without touching spec-md",
    )
    derived_keys: list[set[tuple[str, str]]] = []
    original_derive = rows.derive

    def _recording_derive(context: Any, keys_arg: Any, delta: Any) -> None:
        derived_keys.append(set(keys_arg))
        original_derive(context, keys_arg, delta)

    with patch.object(rows, "derive", _recording_derive):
        facts.catch_up(instance, now=_EVAL_TIME)
    assert all(
        not (family == rows.SNAPSHOT_SOURCE and json.loads(key)[0] == "spec-md")
        for batch in derived_keys
        for family, key in batch
    )
    _assert_warm_matches_oracle(instance)

    # Step 4: Replace binary spec-pdf -> drifts with "changed"; supersede Claim -> clears drift
    pdf_v2 = b"%PDF-1.7\n\x00\xff\xfe v2 DIFFERENT binary bytes"
    _register_and_write_snapshot(
        instance,
        keys,
        source_id="spec-pdf",
        content=pdf_v2,
        label="spec.pdf",
        replace=True,
        because="replace binary snapshot",
    )
    after_pdf_v2 = _assert_warm_matches_oracle(instance)
    pdf_drifted = [
        i
        for i in after_pdf_v2.items
        if i.reason == "citation_drifted" and f"subjects/{KIND}/c-pdf.json" in i.related_identities
    ]
    assert len(pdf_drifted) == 1
    assert pdf_drifted[0].detail["drift_state"] == "changed"

    # Update Claim to cite pdf_v2 -> drift clears!
    obs_pdf_v2 = select_snapshot_observation(pdf_v2, source_id="spec-pdf", whole=True)
    rebound = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=(
                SetChange(
                    subject=f"{KIND}/c-pdf",
                    field="title",
                    value="PDF v2",
                    evidence=SnapshotEvidence(source_id="spec-pdf", observation=obs_pdf_v2),
                ),
            ),
            because="cite updated spec-pdf v2",
        ),
        caller=_caller(keys),
    )
    assert rebound.status == "accepted", rebound
    after_rebind = _assert_warm_matches_oracle(instance)
    assert [
        i
        for i in after_rebind.items
        if i.reason == "citation_drifted" and f"subjects/{KIND}/c-pdf.json" in i.related_identities
    ] == []


def test_snapshot_replace_drift_is_o_citing_claims_across_two_instance_sizes(
    tmp_path: Path,
) -> None:
    """Cost-model proof: updating 1 named snapshot cited by 2 Claims does constant work
    whether the instance holds 5 or 50 unrelated Claims and Sources."""

    measurements: list[tuple[set[tuple[str, str]], int, int]] = []
    for unrelated_count in (5, 50):
        world_dir = tmp_path / f"world-{unrelated_count}"
        world_dir.mkdir()
        instance, keys = _seed_family_admitting_world(world_dir)

        # Seed N unrelated snapshot Sources & Claims in one batch
        unrelated_changes: list[SetChange] = []
        unrelated_sources: list[WriteSourceRegistration] = []
        for idx in range(unrelated_count):
            sid = f"other-snap-{idx:03d}"
            body = f"# Other {idx}\n\nUnrelated fact {idx}.\n".encode()
            stored = instance.body_store().store(body)
            obs = select_snapshot_observation(body, source_id=sid, anchor=f"Unrelated fact {idx}.")
            unrelated_sources.append(
                WriteSourceRegistration(
                    source_id=sid,
                    spec=SnapshotSourceSpec(
                        body_digest=stored.digest,
                        byte_length=len(body),
                        label=f"other-{idx}.md",
                    ),
                )
            )
            unrelated_changes.append(
                SetChange(
                    subject=f"{KIND}/unrelated-{idx:03d}",
                    field="title",
                    value=f"Other {idx}",
                    evidence=SnapshotEvidence(source_id=sid, observation=obs),
                )
            )

        target_v1 = b"# Target\n\nKeep this anchor intact.\nChange this anchor soon.\n"
        target_v1_stored = instance.body_store().store(target_v1)
        obs_keep = select_snapshot_observation(
            target_v1, source_id="target-snap", anchor="Keep this anchor intact."
        )
        obs_change = select_snapshot_observation(
            target_v1, source_id="target-snap", anchor="Change this anchor soon."
        )
        unrelated_sources.append(
            WriteSourceRegistration(
                source_id="target-snap",
                spec=SnapshotSourceSpec(
                    body_digest=target_v1_stored.digest,
                    byte_length=len(target_v1),
                    label="target.md",
                ),
            )
        )
        unrelated_changes.extend(
            (
                SetChange(
                    subject=f"{KIND}/target-keep",
                    field="title",
                    value="Keep",
                    evidence=SnapshotEvidence(source_id="target-snap", observation=obs_keep),
                ),
                SetChange(
                    subject=f"{KIND}/target-change",
                    field="title",
                    value="Change",
                    evidence=SnapshotEvidence(source_id="target-snap", observation=obs_change),
                ),
            )
        )
        seed_outcome = service_playbill_write(
            instance,
            request=WriteRequest(
                changes=tuple(unrelated_changes),
                sources=tuple(unrelated_sources),
                because=f"seed {unrelated_count} unrelated sources + 1 target snapshot",
            ),
            caller=_caller(keys),
        )
        assert seed_outcome.status == "accepted", seed_outcome
        facts.catch_up(instance, now=_EVAL_TIME)

        # Replace ONLY target-snap with v2 (1 anchor intact, 1 anchor removed)
        target_v2 = b"# Target\n\nKeep this anchor intact.\nCompletely rewritten line.\n"
        target_v2_digest = _sha256(target_v2)
        _register_and_write_snapshot(
            instance,
            keys,
            source_id="target-snap",
            content=target_v2,
            label="target.md",
            replace=True,
            because="replace target-snap with v2",
        )

        derived_keys: set[tuple[str, str]] = set()
        original_derive = rows.derive

        def _counting_derive(
            context: Any,
            keys_arg: Any,
            delta: Any,
            *,
            _orig: Any = original_derive,
            _out: set[tuple[str, str]] = derived_keys,
        ) -> None:
            _out.update(keys_arg)
            _orig(context, keys_arg, delta)

        store = instance.body_store()
        cas_reads = [0]
        original_read = store.read

        def _counting_read(
            digest: str,
            *,
            access: Any,
            _orig: Any = original_read,
            _target: str = target_v2_digest,
            _count: list[int] = cas_reads,
        ) -> bytes:
            if digest == _target:
                _count[0] += 1
            return _orig(digest, access=access)

        with (
            patch.object(rows, "derive", _counting_derive),
            patch.object(store, "read", _counting_read),
            patch.object(instance, "body_store", return_value=store),
        ):
            facts.catch_up(instance, now=_EVAL_TIME)

        result = _assert_warm_matches_oracle(instance)
        drifted = [i for i in result.items if i.reason == "citation_drifted"]
        derived_sources = sorted((family, json.loads(key)[0]) for family, key in derived_keys)
        measurements.append((derived_sources, cas_reads[0], len(drifted)))

    # Identical O(citing claims of target-snap) work at both 5 and 50 unrelated sources:
    assert measurements == [
        ([(rows.SNAPSHOT_SOURCE, "target-snap"), (rows.SNAPSHOT_SOURCE, "target-snap")], 1, 1),
        ([(rows.SNAPSHOT_SOURCE, "target-snap"), (rows.SNAPSHOT_SOURCE, "target-snap")], 1, 1),
    ]


def _whole_file_obs(source_id: str, content: bytes) -> FileEvidence:
    digest = _sha256(content)
    return FileEvidence(
        file=source_id,
        whole=True,
        observation=WorkingSelectionObservation(
            source_id=source_id,
            coordinate=WorkingDigestCoordinate(
                source_content_digest=digest,
                source_byte_length=len(content),
            ),
            selected_content_base64=base64.b64encode(content).decode("ascii"),
            selected_bytes_digest=digest,
            selector=WorkingAnchorWindow(
                anchor="(whole file)",
                start_byte=0,
                end_byte=len(content),
                observed_occurrence_count=1,
                whole=True,
            ),
        ),
    )


def _source_observation(source_id: str, content: bytes) -> next_module.NextSourceObservation:
    return next_module.NextSourceObservation(
        source_id=source_id,
        observed_source_digest=_sha256(content),
        byte_length=len(content),
        marker_summaries=(),
        occurrences=(),
        commitment_scan_proofs=(),
        citation_window_observations=(),
        scan_notes=(),
        marker_notes=(),
    )


def test_scoped_observed_source_ids_omits_unrequested_sources_and_preserves_in_scope_findings(
    tmp_path: Path,
) -> None:
    """Option A: opt-in ``observed_source_ids`` evaluates only requested workspace sources."""
    import pytest
    from pydantic import ValidationError

    from cruxible_client.contracts import NextResult
    from cruxible_core.service.discovery.next import (
        NextCursorMismatch,
        NextDriftObservation,
        playbill_next_result_digest,
    )

    instance, keys = _seed_family_admitting_world(tmp_path)
    ws_a = b"alpha whole source\n"
    ws_b = b"beta whole source\n"
    ws_c = b"gamma whole source\n"
    ws_partner = b"partner whole source\n"
    snap_bytes = b"# Snap\n\nSnapshot clause.\n"
    remote_bytes = b"# Remote\n\nRemote clause.\n"
    snap_stored = instance.body_store().store(snap_bytes)
    snap_obs = select_snapshot_observation(
        snap_bytes, source_id="a-snap-before", anchor="Snapshot clause."
    )

    outcome = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=(
                SetChange(
                    subject=f"{KIND}/c-snap",
                    field="title",
                    value="Snap",
                    evidence=SnapshotEvidence(source_id="a-snap-before", observation=snap_obs),
                ),
                SetChange(
                    subject=f"{KIND}/c-remote",
                    field="title",
                    value="Remote",
                    evidence=_file_obs("a-remote-before", remote_bytes, "Remote clause."),
                ),
                SetChange(
                    subject=f"{KIND}/c-a",
                    field="title",
                    value="Alpha",
                    evidence=_whole_file_obs("ws-a", ws_a),
                ),
                SetChange(
                    subject=f"{KIND}/c-b",
                    field="title",
                    value="Beta",
                    evidence=_whole_file_obs("ws-b", ws_b),
                ),
                SetChange(
                    subject=f"{KIND}/c-c",
                    field="title",
                    value="Gamma",
                    evidence=_whole_file_obs("ws-c", ws_c),
                ),
                SetChange(
                    subject=f"{KIND}/c-partner",
                    field="title",
                    value="Partner",
                    evidence=_whole_file_obs("ws-partner", ws_partner),
                ),
            ),
            sources=(
                WriteSourceRegistration(
                    source_id="a-snap-before",
                    spec=SnapshotSourceSpec(
                        body_digest=snap_stored.digest,
                        byte_length=len(snap_bytes),
                        label="snap.md",
                    ),
                ),
                WriteSourceRegistration(
                    source_id="a-remote-before",
                    spec=RemoteSourceSpec(
                        uri="https://docs.example.com/before",
                        provider="web.fetch",
                    ),
                ),
                WriteSourceRegistration(
                    source_id="ws-a",
                    spec=WorkspaceSourceSpec(root="default", path="docs/a.md"),
                ),
                WriteSourceRegistration(
                    source_id="ws-b",
                    spec=WorkspaceSourceSpec(root="default", path="docs/b.md"),
                ),
                WriteSourceRegistration(
                    source_id="ws-c",
                    spec=WorkspaceSourceSpec(root="default", path="docs/c.md"),
                ),
                WriteSourceRegistration(
                    source_id="ws-partner",
                    spec=WorkspaceSourceSpec(root="partner-repo", path="docs/partner.md"),
                ),
            ),
            because="seed mixed workspace, snapshot, and remote sources",
        ),
        caller=_caller(keys),
    )
    assert outcome.status == "accepted", outcome

    # 1. Fail-closed default (unscoped partial observation) keeps citation_source_unobserved
    #    for every unobserved workspace source and omits both new status fields on the wire.
    unscoped_obs = NextWorkspaceObservation(
        source_observations=(_source_observation("ws-a", ws_a),),
    )
    assert "observed_source_ids" not in unscoped_obs.model_dump(mode="json")
    unscoped = _assert_warm_matches_oracle(instance, workspace_observation=unscoped_obs)
    unscoped_ids = sorted(
        str(item.detail["source_id"])
        for item in unscoped.items
        if item.reason == "citation_source_unobserved"
    )
    assert unscoped_ids == ["ws-b", "ws-c", "ws-partner"]
    unscoped_status_json = unscoped.model_dump(mode="json")["status"]
    assert "observed_source_ids" not in unscoped_status_json
    assert "unobserved_sources_omitted" not in unscoped_status_json
    assert unscoped.result_digest == playbill_next_result_digest(unscoped)

    def _cit_rows(res: Any) -> list[Any]:
        return [
            item
            for item in res.items
            if item.reason in {"citation_source_unobserved", "citation_drifted"}
        ]

    # 2. Scoped single clean source: zero citation_source_unobserved rows, compact status set,
    #    and out-of-scope unattached root (partner-repo) is NOT leaked into unobserved_roots.
    scoped_clean = _assert_warm_matches_oracle(
        instance,
        workspace_observation=NextWorkspaceObservation(
            source_observations=(_source_observation("ws-a", ws_a),),
            observed_roots=("default",),
            observed_source_ids=("ws-a",),
        ),
    )
    assert _cit_rows(scoped_clean) == []
    assert scoped_clean.status.observed_source_ids == ("ws-a",)
    assert scoped_clean.status.unobserved_sources_omitted is True
    assert scoped_clean.status.unobserved_roots == ()
    public = NextResult.model_validate(scoped_clean.model_dump(mode="json"))
    assert public.status.observed_source_ids == ["ws-a"]
    assert public.status.unobserved_sources_omitted is True

    # 3. Scoped observation covering ALL cited workspace sources (while snapshot & remote stay
    #    outside observed_source_ids): unobserved_sources_omitted is False and omitted on wire.
    all_ws = (
        _source_observation("ws-a", ws_a),
        _source_observation("ws-b", ws_b),
        _source_observation("ws-c", ws_c),
        _source_observation("ws-partner", ws_partner),
    )
    scoped_all = _assert_warm_matches_oracle(
        instance,
        workspace_observation=NextWorkspaceObservation(
            source_observations=all_ws,
            observed_source_ids=("ws-a", "ws-b", "ws-c", "ws-partner"),
        ),
    )
    assert _cit_rows(scoped_all) == []
    assert scoped_all.status.observed_source_ids == ("ws-a", "ws-b", "ws-c", "ws-partner")
    assert scoped_all.status.unobserved_sources_omitted is False
    scoped_all_json = scoped_all.model_dump(mode="json")["status"]
    assert scoped_all_json["observed_source_ids"] == ["ws-a", "ws-b", "ws-c", "ws-partner"]
    assert "unobserved_sources_omitted" not in scoped_all_json

    # Distinct result_digest between scoped-all and unscoped-all even when items match identically.
    unscoped_all = _assert_warm_matches_oracle(
        instance,
        workspace_observation=NextWorkspaceObservation(source_observations=all_ws),
    )
    assert unscoped_all.items == scoped_all.items
    assert scoped_all.result_digest != unscoped_all.result_digest

    # 4. In-scope findings are still reported accurately:
    #    - ws-a drifted -> citation_drifted(changed)
    #    - ws-b absent in observed root -> citation_drifted(gone)
    #    - ws-partner in unattached root -> status.unobserved_roots=("partner-repo",)
    #    - ws-c out of scope -> omitted (unobserved_sources_omitted=True)
    scoped_mixed = _assert_warm_matches_oracle(
        instance,
        workspace_observation=NextWorkspaceObservation(
            source_observations=(_source_observation("ws-a", b"edited alpha\n"),),
            observed_roots=("default",),
            observed_source_ids=("ws-a", "ws-b", "ws-partner"),
        ),
    )
    assert scoped_mixed.status.observed_source_ids == ("ws-a", "ws-b", "ws-partner")
    assert scoped_mixed.status.unobserved_sources_omitted is True
    assert scoped_mixed.status.unobserved_roots == ("partner-repo",)
    by_src = {
        str(item.detail["logical_source"]["identity"]): (item.reason, item.detail["drift_state"])
        for item in _cit_rows(scoped_mixed)
    }
    assert by_src == {
        "ws-a": ("citation_drifted", "changed"),
        "ws-b": ("citation_drifted", "gone"),
    }

    # 5. In-scope unobserved without observed_roots emits citation_source_unobserved only for scope,
    #    and pagination preserves whole-queue result_digest across every page.
    scoped_unobs_obs = NextWorkspaceObservation(
        source_observations=(),
        observed_source_ids=("ws-a", "ws-b"),
    )
    whole = _assert_warm_matches_oracle(instance, workspace_observation=scoped_unobs_obs)
    assert sorted(str(i.detail["source_id"]) for i in _cit_rows(whole)) == ["ws-a", "ws-b"]
    assert whole.status.unobserved_sources_omitted is True
    profile = CoverageAccessProfile(
        profile_id="scoped-page", permitted_access_classes=("instance", "public")
    )
    pages = [
        service_playbill_next(
            instance,
            request=NextRequest(
                evaluation_time=_EVAL_TIME,
                access_profile=profile,
                limit=5,
                workspace_observation=scoped_unobs_obs,
            ),
        )
    ]
    assert pages[0].next_cursor is not None
    first_cursor = pages[0].next_cursor
    while pages[-1].next_cursor is not None:
        pages.append(
            service_playbill_next(
                instance,
                request=NextRequest(
                    evaluation_time=_EVAL_TIME,
                    access_profile=profile,
                    limit=5,
                    cursor=pages[-1].next_cursor,
                    workspace_observation=scoped_unobs_obs,
                ),
            )
        )
    assert tuple(item for page in pages for item in page.items) == whole.items
    assert {page.result_digest for page in pages} == {whole.result_digest}
    with pytest.raises(NextCursorMismatch):
        service_playbill_next(
            instance,
            request=NextRequest(
                evaluation_time=_EVAL_TIME,
                access_profile=profile,
                limit=5,
                cursor=first_cursor,
                workspace_observation=NextWorkspaceObservation(
                    source_observations=(),
                    observed_source_ids=("ws-a", "ws-c"),
                ),
            ),
        )

    # 6. Empty observed_source_ids=() stays explicit on the wire as [] with zero source rows.
    empty_scope = _assert_warm_matches_oracle(
        instance,
        workspace_observation=NextWorkspaceObservation(observed_source_ids=()),
    )
    assert _cit_rows(empty_scope) == []
    assert empty_scope.status.observed_source_ids == ()
    assert empty_scope.status.unobserved_sources_omitted is True
    assert empty_scope.model_dump(mode="json")["status"]["observed_source_ids"] == []

    # 7. Access profile without "instance" permission does not disclose source scope or omission.
    public_only = service_playbill_next(
        instance,
        request=NextRequest(
            evaluation_time=_EVAL_TIME,
            access_profile=CoverageAccessProfile(
                profile_id="public-only", permitted_access_classes=("public",)
            ),
            workspace_observation=NextWorkspaceObservation(observed_source_ids=("ws-a",)),
        ),
    )
    assert public_only.status.observed_source_ids is None
    assert public_only.status.unobserved_sources_omitted is False

    # 8. Fail-closed model validators.
    with pytest.raises(ValidationError, match="sorted and unique"):
        NextWorkspaceObservation(observed_source_ids=("ws-b", "ws-a"))
    with pytest.raises(ValidationError, match="sorted and unique"):
        NextWorkspaceObservation(observed_source_ids=("ws-a", "ws-a"))
    with pytest.raises(ValidationError, match="invalid"):
        NextWorkspaceObservation(observed_source_ids=("BAD ID",))
    with pytest.raises(ValidationError, match="included in observed_source_ids"):
        NextWorkspaceObservation(
            source_observations=(_source_observation("ws-b", ws_b),),
            observed_source_ids=("ws-a",),
        )
    with pytest.raises(ValidationError, match="cannot be combined with drift_observations"):
        NextWorkspaceObservation(
            drift_observations=(
                NextDriftObservation(
                    citation_id="sha256:" + "1" * 64,
                    expected_commitment_digest="sha256:" + "2" * 64,
                    observed_commitment_digest="sha256:" + "3" * 64,
                ),
            ),
            observed_source_ids=("ws-a",),
        )
    with pytest.raises(ValidationError, match="unobserved_sources_omitted requires"):
        next_module.PlaybillNextStatusV1.model_validate(
            {
                **scoped_clean.status.model_dump(mode="json"),
                "observed_source_ids": None,
                "unobserved_sources_omitted": True,
            }
        )


def test_repin_and_workspace_helper_honor_observed_source_ids(tmp_path: Path) -> None:
    """Out-of-scope sources in repin report unobserved (not gone), and helper emits scope."""
    from types import SimpleNamespace

    from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage
    from cruxible_client.contracts.claims import parse_claim
    from cruxible_client.contracts.repin import RepinRequest
    from cruxible_core.service.authoring.repin import _RepinPlanner

    inst_dir = tmp_path / "inst"
    inst_dir.mkdir()
    instance, keys = _seed_family_admitting_world(inst_dir)
    ws_a = b"alpha source\n"
    ws_b = b"beta source\n"
    outcome = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=(
                SetChange(
                    subject=f"{KIND}/ra",
                    field="title",
                    value="A",
                    evidence=_whole_file_obs("ws-a", ws_a),
                ),
                SetChange(
                    subject=f"{KIND}/rb",
                    field="title",
                    value="B",
                    evidence=_whole_file_obs("ws-b", ws_b),
                ),
            ),
            sources=(
                WriteSourceRegistration(
                    source_id="ws-a",
                    spec=WorkspaceSourceSpec(root="default", path="docs/a.md"),
                ),
                WriteSourceRegistration(
                    source_id="ws-b",
                    spec=WorkspaceSourceSpec(root="default", path="docs/b.md"),
                ),
            ),
            because="seed two workspace claims for repin scope test",
        ),
        caller=_caller(keys),
    )
    assert outcome.status == "accepted", outcome
    head = instance.accepted_coordinate()
    tree = instance.tree_at(head.git_oid)
    claim_b = next(
        parse_claim(raw, path=path)
        for path, raw in sorted(tree.items())
        if path.startswith("claims/")
        and parse_claim(raw, path=path).statement.subject.artifact_path.endswith("/rb.json")
        and parse_claim(raw, path=path).statement.predicate == f"{KIND}.title"
    )

    # Scoped to ws-a only (with observed_roots=("default",)): ws-b is UNOBSERVED, not gone.
    out_of_scope_obs = NextWorkspaceObservation(
        source_observations=(_source_observation("ws-a", ws_a),),
        observed_roots=("default",),
        observed_source_ids=("ws-a",),
    ).model_dump(mode="json")
    planner_unobs = _RepinPlanner(
        instance,
        head=head,
        read_at=head,
        evaluation_time=_EVAL_TIME,
        request=RepinRequest(
            all_stale=True,
            because="check out-of-scope source",
            workspace_observation=out_of_scope_obs,
        ),
    )
    reason_u = planner_unobs._citation_drift_reason(claim_b)  # noqa: SLF001
    assert reason_u == "workspace_citation_unobserved"
    assert "ws-b" in planner_unobs._required_workspace_sources  # noqa: SLF001

    # Scoped to ws-b with ws-b absent and root default observed: ws-b IS gone.
    in_scope_missing_obs = NextWorkspaceObservation(
        source_observations=(),
        observed_roots=("default",),
        observed_source_ids=("ws-b",),
    ).model_dump(mode="json")
    planner_gone = _RepinPlanner(
        instance,
        head=head,
        read_at=head,
        evaluation_time=_EVAL_TIME,
        request=RepinRequest(
            all_stale=True,
            because="check missing in-scope source",
            workspace_observation=in_scope_missing_obs,
        ),
    )
    reason_g = planner_gone._citation_drift_reason(claim_b)  # noqa: SLF001
    assert reason_g == "workspace_citation_gone"

    # Helper emits sorted unique observed_source_ids even on empty early-return (missing file),
    # and omits it completely when only_source_ids is None.
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    fake_client = SimpleNamespace()
    scoped_dict, _ = observe_next_workspace_with_coverage(
        fake_client,  # type: ignore[arg-type]
        "inst_dummy",
        ws_dir,
        only_source_ids=("ws-b", "ws-a", "ws-b"),
    )
    assert scoped_dict["observed_source_ids"] == ["ws-a", "ws-b"]
    unscoped_dict, _ = observe_next_workspace_with_coverage(
        fake_client,  # type: ignore[arg-type]
        "inst_dummy",
        ws_dir,
        observation={
            "tag": "playbill-next-workspace-observation-v1",
            "floor_status": "not_configured",
            "installed_coordinate": None,
            "drift_observations": None,
            "source_observations": [],
        },
    )
    assert "observed_source_ids" not in unscoped_dict

    # Finding 5a: scoped single-citation Claim with no observed_roots or source_observations
    # must report unobserved (matching `next`), never invent `workspace_citation_gone`.
    no_roots_obs = NextWorkspaceObservation(observed_source_ids=("ws-b",)).model_dump(mode="json")
    planner_no_roots = _RepinPlanner(
        instance,
        head=head,
        read_at=head,
        evaluation_time=_EVAL_TIME,
        request=RepinRequest(
            all_stale=True,
            because="check missing observed_roots does not invent gone",
            workspace_observation=no_roots_obs,
        ),
    )
    assert planner_no_roots._citation_drift_reason(claim_b) == "workspace_citation_unobserved"  # noqa: SLF001

    # Finding 5b: two-citation Claim citing in-scope ws-a (absent under observed root) and
    # out-of-scope ws-b must report `workspace_citation_gone`, not hide it as `unobserved`.
    dual_outcome = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=(
                SetChange(
                    subject=f"{KIND}/rdual",
                    field="title",
                    value="Dual",
                    evidence=(_whole_file_obs("ws-a", ws_a), _whole_file_obs("ws-b", ws_b)),
                ),
            ),
            because="seed two-citation claim for repin scope precedence",
        ),
        caller=_caller(keys),
    )
    assert dual_outcome.status == "accepted", dual_outcome
    dual_head = instance.accepted_coordinate()
    dual_tree = instance.tree_at(dual_head.git_oid)
    claim_dual = next(
        parse_claim(raw, path=path)
        for path, raw in sorted(dual_tree.items())
        if path.startswith("claims/")
        and parse_claim(raw, path=path).statement.subject.artifact_path.endswith("/rdual.json")
        and parse_claim(raw, path=path).statement.predicate == f"{KIND}.title"
    )
    dual_gone_obs = NextWorkspaceObservation(
        source_observations=(),
        observed_roots=("default",),
        observed_source_ids=("ws-a",),
    ).model_dump(mode="json")
    planner_dual_gone = _RepinPlanner(
        instance,
        head=dual_head,
        read_at=dual_head,
        evaluation_time=_EVAL_TIME,
        request=RepinRequest(
            all_stale=True,
            because="in-scope gone overrides out-of-scope missing",
            workspace_observation=dual_gone_obs,
        ),
    )
    assert planner_dual_gone._citation_drift_reason(claim_dual) == "workspace_citation_gone"  # noqa: SLF001

    # When in-scope ws-a is present and clean, out-of-scope ws-b is still collected as unobserved.
    dual_clean_a_obs = NextWorkspaceObservation(
        source_observations=(_source_observation("ws-a", ws_a),),
        observed_roots=("default",),
        observed_source_ids=("ws-a",),
    ).model_dump(mode="json")
    planner_dual_missing = _RepinPlanner(
        instance,
        head=dual_head,
        read_at=dual_head,
        evaluation_time=_EVAL_TIME,
        request=RepinRequest(
            all_stale=True,
            because="collect out-of-scope source after in-scope passes",
            workspace_observation=dual_clean_a_obs,
        ),
    )
    assert (
        planner_dual_missing._citation_drift_reason(claim_dual) == "workspace_citation_unobserved"
    )  # noqa: SLF001
    assert "ws-b" in planner_dual_missing._required_workspace_sources  # noqa: SLF001

    # Finding 3: SDK observe_next_workspace_with_coverage must never read or send bytes outside
    # only_source_ids even on fallback when governed listing fails or is unavailable.
    import yaml

    ws_filter = tmp_path / "ws_filter"
    (ws_filter / "docs").mkdir(parents=True)
    (ws_filter / ".cruxible").mkdir(parents=True)
    (ws_filter / "docs" / "a.md").write_bytes(ws_a)
    (ws_filter / "docs" / "b.md").write_bytes(ws_b)
    (ws_filter / ".cruxible" / "files.yaml").write_text(
        yaml.safe_dump(
            {
                "format": "cruxible-sources-v1",
                "sources": {
                    "ws-a": {"class": "workspace", "path": "docs/a.md"},
                    "ws-b": {"class": "workspace", "path": "docs/b.md"},
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    sent_sources: list[str] = []

    class RecordingFallbackClient:
        def list_sources(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("governed listing unavailable")

        def resolve_coverage(self, _instance_id: str, **kwargs: Any) -> Any:
            from cruxible_core.coverage.adapter import WorkingSourceObservation
            from cruxible_core.service.discovery.coverage import service_resolve_playbill_coverage

            sent_sources.extend(str(item["source"]["identity"]) for item in kwargs["observations"])
            obs = [WorkingSourceObservation.model_validate(item) for item in kwargs["observations"]]
            res = service_resolve_playbill_coverage(
                instance,
                instance_id="inst_dummy",
                observations=obs,
                only_observed_sources=bool(kwargs.get("only_observed_sources", False)),
            )
            return SimpleNamespace(
                coordinate=res.at,
                result=res.model_dump(mode="json"),
                observation_receipt=None,
            )

    pre_obs: dict[str, object] = {
        "tag": "playbill-next-workspace-observation-v1",
        "floor_status": "not_configured",
        "installed_coordinate": None,
        "drift_observations": None,
        "source_observations": [
            {"source_id": "ws-a", "observed_source_digest": _sha256(ws_a)},
            {"source_id": "ws-b", "observed_source_digest": _sha256(ws_b)},
        ],
        "missing_bindings": [
            {
                "tag": "playbill-next-missing-binding-v1",
                "source_id": "ws-b",
                "document_id": None,
                "locator": "docs/b.md",
            }
        ],
    }
    filtered_obs, _ = observe_next_workspace_with_coverage(
        RecordingFallbackClient(),  # type: ignore[arg-type]
        "inst_dummy",
        ws_filter,
        observation=pre_obs,
        only_source_ids=("ws-a",),
    )
    assert sent_sources == ["ws-a"], sent_sources
    assert filtered_obs["observed_source_ids"] == ["ws-a"]
    assert "observed_roots" not in filtered_obs
    assert "missing_bindings" not in filtered_obs
    validated_filtered = NextWorkspaceObservation.model_validate(filtered_obs)
    assert validated_filtered.observed_source_ids == ("ws-a",)
    assert validated_filtered.source_observations is None or all(
        src.source_id == "ws-a" for src in validated_filtered.source_observations
    )


def test_eligible_workspace_sources_tracks_source_class_transitions_incrementally(
    tmp_path: Path,
) -> None:
    """Incremental facts catch-up updates eligible_workspace_sources across Source transitions."""
    from cruxible_client.contracts.authoring.inputs import SourceInput
    from cruxible_client.contracts.authoring_landing import AuthoringLanded
    from cruxible_client.contracts.sources import RemoteSourceSpec, WorkspaceSourceSpec
    from cruxible_client.contracts.write import (
        SetChange,
        WriteRequest,
        WriteSourceRegistration,
    )
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.consumers.next import facts as next_facts
    from cruxible_core.service.authoring.landing import service_land_authoring_submit

    instance, keys = _seed_family_admitting_world(tmp_path)
    ws_a = b"alpha workspace body\n"
    rem_bytes = b"# Remote\n\nRemote body.\n"
    legacy_bytes = b"# Legacy\n\nLegacy body.\n"

    # 1. Seed ws-a (workspace) + rem-1 (live remote) + legacy-1 (unregistered).
    outcome = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=(
                SetChange(
                    subject=f"{KIND}/s-ws",
                    field="title",
                    value="WS",
                    evidence=_whole_file_obs("ws-a", ws_a),
                ),
                SetChange(
                    subject=f"{KIND}/s-rem",
                    field="title",
                    value="Remote",
                    evidence=_file_obs("rem-1", rem_bytes, "Remote body."),
                ),
                SetChange(
                    subject=f"{KIND}/s-leg",
                    field="title",
                    value="Legacy",
                    evidence=_file_obs("legacy-1", legacy_bytes, "Legacy body."),
                ),
            ),
            sources=(
                WriteSourceRegistration(
                    source_id="ws-a",
                    spec=WorkspaceSourceSpec(root="default", path="docs/a.md"),
                ),
                WriteSourceRegistration(
                    source_id="rem-1",
                    spec=RemoteSourceSpec(uri="https://example.com/rem-1", provider="web.fetch"),
                ),
            ),
            because="seed workspace, remote, and legacy sources",
        ),
        caller=_caller(keys),
    )
    assert outcome.status == "accepted", outcome
    next_facts.catch_up(instance, now=_EVAL_TIME)

    scoped_obs = NextWorkspaceObservation(
        source_observations=(_source_observation("ws-a", ws_a),),
        observed_roots=("default",),
        observed_source_ids=("ws-a",),
    )
    # legacy-1 is unregistered -> eligible -> unobserved_sources_omitted is True.
    res1 = _assert_warm_matches_oracle(instance, workspace_observation=scoped_obs)
    assert res1.status.unobserved_sources_omitted is True

    coordinator = AuthoringIntentCoordinator.for_instance(instance)
    actor = AuthenticatedActor(actor_id="owner")

    def _land(authoring_input: SourceInput) -> Any:
        intent = coordinator.create_input(
            actor=actor,
            input=authoring_input,
            canonical_timestamp="2026-12-02T12:00:00.000000Z",
        ).intent
        submitted = coordinator.submit(actor=actor, intent_id=intent.intent_id)
        return service_land_authoring_submit(
            coordinator,
            actor=actor,
            submitted=submitted,
            accept="if_allowed",
            may_activate=True,
        )

    # 2. Register legacy-1 as live remote -> both non-ws-a sources are now live remote -> False!
    reg_res = _land(
        SourceInput(
            kind="source",
            source_id="legacy-1",
            spec=RemoteSourceSpec(uri="https://example.com/legacy-1", provider="web.fetch"),
        )
    )
    assert isinstance(reg_res.outcome, AuthoringLanded), reg_res
    next_facts.catch_up(instance, now=_EVAL_TIME)
    res2 = _assert_warm_matches_oracle(instance, workspace_observation=scoped_obs)
    assert res2.status.unobserved_sources_omitted is False

    # 3. Retire rem-1 -> retired registration falls back to legacy -> eligible -> True again!
    ret_res = _land(SourceInput(kind="source", source_id="rem-1", retire=True))
    assert isinstance(ret_res.outcome, AuthoringLanded), ret_res
    next_facts.catch_up(instance, now=_EVAL_TIME)
    res3 = _assert_warm_matches_oracle(instance, workspace_observation=scoped_obs)
    assert res3.status.unobserved_sources_omitted is True


def test_long_registered_source_ids_up_to_256_chars_work_end_to_end_in_next(
    tmp_path: Path,
) -> None:
    """Source IDs up to 256 chars observe cleanly in next and missing bindings."""
    import pytest
    from pydantic import ValidationError

    from cruxible_core.service.discovery.next import NextMissingBinding

    instance, keys = _seed_family_admitting_world(tmp_path)
    long_129 = "a" + "b" * 128
    long_232 = "m" + "c" * 231
    long_256 = "z" + "d" * 255
    too_long_257 = "a" + "e" * 256
    assert len(long_129) == 129
    assert len(long_232) == 232
    assert len(long_256) == 256

    body_129 = b"content for 129-char source id\n"
    body_232 = b"content for 232-char source id\n"
    outcome = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=(
                SetChange(
                    subject=f"{KIND}/long129",
                    field="title",
                    value="Long 129",
                    evidence=_whole_file_obs(long_129, body_129),
                ),
                SetChange(
                    subject=f"{KIND}/long232",
                    field="title",
                    value="Long 232",
                    evidence=_whole_file_obs(long_232, body_232),
                ),
            ),
            sources=(
                WriteSourceRegistration(
                    source_id=long_129,
                    spec=WorkspaceSourceSpec(root="default", path="docs/long129.md"),
                ),
                WriteSourceRegistration(
                    source_id=long_232,
                    spec=WorkspaceSourceSpec(root="default", path="docs/long232.md"),
                ),
                WriteSourceRegistration(
                    source_id=long_256,
                    spec=WorkspaceSourceSpec(root="default", path="docs/long256.md"),
                ),
            ),
            because="seed 129-char, 232-char, and 256-char workspace sources",
        ),
        caller=_caller(keys),
    )
    assert outcome.status == "accepted", outcome

    # Scoped observation with 129-char source ID + 256-char missing binding.
    bare_scope = NextWorkspaceObservation(observed_source_ids=(long_129, long_256))
    assert bare_scope.observed_source_ids == (long_129, long_256)

    full_obs = NextWorkspaceObservation(
        source_observations=(_source_observation(long_129, body_129),),
        observed_roots=("default",),
        observed_source_ids=(long_129,),
        missing_bindings=(NextMissingBinding(source_id=long_256, locator="docs/long256.md"),),
    )
    res = _assert_warm_matches_oracle(instance, workspace_observation=full_obs)
    assert res.status.observed_source_ids == (long_129,)
    assert res.status.unobserved_sources_omitted is True
    assert not any(
        item.reason in {"citation_source_unobserved", "citation_drifted"} for item in res.items
    )

    # Full observation covering both cited long sources plus 256-char observation model acceptance.
    both_obs = NextWorkspaceObservation(
        source_observations=(
            _source_observation(long_129, body_129),
            _source_observation(long_232, body_232),
            _source_observation(long_256, b"registered 256-char source\n"),
        ),
        observed_roots=("default",),
        observed_source_ids=(long_129, long_232, long_256),
    )
    res_both = _assert_warm_matches_oracle(instance, workspace_observation=both_obs)
    assert res_both.status.unobserved_sources_omitted is False

    # 257-char source ID still fails validation across all three models.
    with pytest.raises(ValidationError):
        NextWorkspaceObservation(observed_source_ids=(too_long_257,))
    with pytest.raises(ValidationError):
        _source_observation(too_long_257, body_129)
    with pytest.raises(ValidationError):
        NextMissingBinding(source_id=too_long_257, locator="docs/too-long.md")


def test_scoped_fallback_prefetched_content_and_pydantic_tuples(tmp_path: Path) -> None:
    """Prefetched fallback bytes reach coverage, tuples are filtered, and no false gone occurs."""
    from types import SimpleNamespace

    from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage
    from cruxible_core.coverage.adapter import WorkingSourceObservation
    from cruxible_core.service.discovery.coverage import service_resolve_playbill_coverage
    from cruxible_core.service.discovery.next import NextMissingBinding

    instance, keys = _seed_family_admitting_world(tmp_path)
    ws_a = b"alpha file body\n"
    ws_b = b"beta file body\n"

    outcome = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=(
                SetChange(
                    subject=f"{KIND}/sa",
                    field="title",
                    value="A",
                    evidence=_whole_file_obs("ws-a", ws_a),
                ),
                SetChange(
                    subject=f"{KIND}/sb",
                    field="title",
                    value="B",
                    evidence=_whole_file_obs("ws-b", ws_b),
                ),
            ),
            sources=(
                WriteSourceRegistration(
                    source_id="ws-a",
                    spec=WorkspaceSourceSpec(root="default", path="docs/a.md"),
                ),
                WriteSourceRegistration(
                    source_id="ws-b",
                    spec=WorkspaceSourceSpec(root="default", path="docs/b.md"),
                ),
            ),
            because="seed two cited workspace sources",
        ),
        caller=_caller(keys),
    )
    assert outcome.status == "accepted", outcome

    ws_dir = tmp_path / "ws_scoped"
    (ws_dir / ".cruxible").mkdir(parents=True)
    (ws_dir / "docs").mkdir(parents=True)
    (ws_dir / "docs" / "a.md").write_bytes(ws_a)
    (ws_dir / "docs" / "b.md").write_bytes(ws_b)
    (ws_dir / ".cruxible" / "files.yaml").write_text(
        "format: cruxible-sources-v1\n"
        "sources:\n"
        "  ws-a:\n"
        "    class: workspace\n"
        "    path: docs/a.md\n"
        "  ws-b:\n"
        "    class: workspace\n"
        "    path: docs/b.md\n"
    )

    sent_sources: list[str] = []

    class BaseCoverageClient:
        def resolve_coverage(self, _instance_id: str, **kwargs: Any) -> Any:
            sent_sources.extend(str(item["source"]["identity"]) for item in kwargs["observations"])
            obs = [WorkingSourceObservation.model_validate(item) for item in kwargs["observations"]]
            res = service_resolve_playbill_coverage(
                instance,
                instance_id="inst_dummy",
                observations=obs,
                only_observed_sources=bool(kwargs.get("only_observed_sources", False)),
            )
            return SimpleNamespace(
                coordinate=res.at,
                result=res.model_dump(mode="json"),
                observation_receipt=None,
            )

    class ThrowingListSourcesClient(BaseCoverageClient):
        def list_sources(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("list_sources failed")

    # 1. Throwing list_sources + observation=None + only_source_ids=["ws-a"]:
    #    prefetched ws-a bytes must still reach coverage and yield a clean queue for ws-a.
    sent_sources.clear()
    obs_throw, _ = observe_next_workspace_with_coverage(
        ThrowingListSourcesClient(),  # type: ignore[arg-type]
        "inst_dummy",
        ws_dir,
        observation=None,
        only_source_ids=("ws-a",),
    )
    assert sent_sources == ["ws-a"], sent_sources
    assert "observed_roots" not in obs_throw
    res_throw = _assert_warm_matches_oracle(
        instance, workspace_observation=NextWorkspaceObservation.model_validate(obs_throw)
    )
    assert not any(
        item.reason in {"citation_source_unobserved", "citation_drifted"}
        for item in res_throw.items
    ), res_throw.items

    # 2. Client without list_sources + observation=None + only_source_ids=["ws-a"]:
    #    prefetched ws-a reaches coverage and does NOT fabricate observed_roots=["default"].
    sent_sources.clear()
    obs_no_list, _ = observe_next_workspace_with_coverage(
        BaseCoverageClient(),  # type: ignore[arg-type]
        "inst_dummy",
        ws_dir,
        observation=None,
        only_source_ids=("ws-a",),
    )
    assert sent_sources == ["ws-a"], sent_sources
    assert "observed_roots" not in obs_no_list
    res_no_list = _assert_warm_matches_oracle(
        instance, workspace_observation=NextWorkspaceObservation.model_validate(obs_no_list)
    )
    assert not any(
        item.reason in {"citation_source_unobserved", "citation_drifted"}
        for item in res_no_list.items
    ), res_no_list.items

    # 3. Client without list_sources and no local catalog -> never asserts observed_roots/gone.
    empty_dir = tmp_path / "ws_empty_no_list"
    empty_dir.mkdir()
    obs_empty, _ = observe_next_workspace_with_coverage(
        BaseCoverageClient(),  # type: ignore[arg-type]
        "inst_dummy",
        empty_dir,
        observation=None,
        only_source_ids=("ws-a",),
    )
    assert "observed_roots" not in obs_empty
    res_empty = _assert_warm_matches_oracle(
        instance, workspace_observation=NextWorkspaceObservation.model_validate(obs_empty)
    )
    assert not any(
        item.reason == "citation_drifted" and item.detail.get("drift_state") == "gone"
        for item in res_empty.items
    )

    # 4. Default Pydantic model_dump() (tuples) + JSON dump both filter out-of-scope entries.
    pydantic_obs = NextWorkspaceObservation(
        source_observations=(
            _source_observation("ws-a", ws_a),
            _source_observation("ws-b", ws_b),
        ),
        missing_bindings=(NextMissingBinding(source_id="other", locator="docs/other.md"),),
    )
    for mode in ("python", "json"):
        sent_sources.clear()
        dumped = pydantic_obs.model_dump(mode=mode)
        filtered, _ = observe_next_workspace_with_coverage(
            ThrowingListSourcesClient(),  # type: ignore[arg-type]
            "inst_dummy",
            ws_dir,
            observation=dumped,
            only_source_ids=("ws-a",),
        )
        assert sent_sources == ["ws-a"], (mode, sent_sources)
        assert "missing_bindings" not in filtered
        validated = NextWorkspaceObservation.model_validate(filtered)
        assert validated.observed_source_ids == ("ws-a",)
        assert validated.source_observations is not None
        assert [s.source_id for s in validated.source_observations] == ["ws-a"]
        res_mode = _assert_warm_matches_oracle(instance, workspace_observation=validated)
        assert not any(item.reason == "workspace_binding_missing" for item in res_mode.items)


def test_long_source_ids_catalog_adapter_and_cite_snapshot_boundary(tmp_path: Path) -> None:
    """v1 catalog adapter, workspace observer, and snapshot cite() handle 129..256-char IDs."""
    from cruxible_client.authoring.cite import cite
    from cruxible_client.authoring.workspace import WorkspaceFiles, observe_next_workspace
    from cruxible_client.contracts.write import SnapshotEvidence

    long_129 = "a" + "b" * 128
    long_232 = "m" + "c" * 231
    long_255 = "y" + "d" * 254
    long_256 = "z" + "e" * 255

    for idx, sid in enumerate((long_129, long_232, long_256)):
        ws_dir = tmp_path / f"ws_{idx}"
        (ws_dir / ".cruxible").mkdir(parents=True)
        (ws_dir / "docs").mkdir(parents=True)
        (ws_dir / "docs" / "short.md").write_text("short body\n")
        (ws_dir / "docs" / "long.md").write_text(f"long body {len(sid)}\n")
        (ws_dir / ".cruxible" / "files.yaml").write_text(
            "format: cruxible-sources-v1\n"
            "sources:\n"
            "  short-id:\n"
            "    class: workspace\n"
            "    path: docs/short.md\n"
            f"  {sid}:\n"
            "    class: workspace\n"
            "    path: docs/long.md\n"
        )
        catalog = WorkspaceFiles(ws_dir)
        names = {entry.name for entry in catalog.file_entries}
        assert names == {"short-id", sid}, (len(sid), names)
        obs = observe_next_workspace(ws_dir, skip_uncited_v1_sources=False)
        obs_ids = {item["source_id"] for item in obs["source_observations"]}  # type: ignore[index]
        assert obs_ids == {"short-id", sid}, (len(sid), obs_ids)

    # cite(..., snapshot=True).resolve(workspace=...) must not raise OSError(ENAMETOOLONG) at 256.
    for sid in (long_255, long_256):
        resolved = cite(sid, snapshot=True).resolve(workspace=tmp_path)
        assert isinstance(resolved, SnapshotEvidence)
        assert resolved.source_id == sid

    # Dotted 256-char source ID (`"a" * 254 + ".z"`) must work across WorkspaceFiles.select,
    # catalogued_path / file-evidence preparation, cite(..., snapshot=True), and snapshot prep.
    from cruxible_client.authoring.doc_writes import _observe_snapshot_evidence
    from cruxible_client.authoring.selectors import catalogued_path

    dotted_256 = "a" * 254 + ".z"
    assert len(dotted_256) == 256
    ws_dot = tmp_path / "ws_dotted_256"
    (ws_dot / ".cruxible").mkdir(parents=True)
    (ws_dot / "body.md").write_text("alpha line\nbeta line\n")
    (ws_dot / ".cruxible" / "files.yaml").write_text(
        "format: cruxible-sources-v1\n"
        "sources:\n"
        f"  {dotted_256}:\n"
        "    class: workspace\n"
        "    path: body.md\n"
    )
    selector = WorkspaceFiles(ws_dot).select(dotted_256)
    assert selector.source_id == dotted_256
    assert selector.path == (ws_dot / "body.md").resolve()
    assert catalogued_path(ws_dot, dotted_256) == "body.md"
    resolved_dot = cite(dotted_256, snapshot=True).resolve(workspace=ws_dot)
    assert isinstance(resolved_dot, SnapshotEvidence)
    assert resolved_dot.source_id == dotted_256 or resolved_dot.snapshot == dotted_256
    prepared_snap, reg = _observe_snapshot_evidence(
        SnapshotEvidence(snapshot=dotted_256, whole=True),
        workspace=ws_dot,
        client=None,
        instance_id=None,
    )
    assert prepared_snap.source_id == dotted_256
    assert prepared_snap.snapshot is None
    assert reg is None


def test_unregistered_cited_ids_excludes_retired_claims_and_stays_flat_with_unrelated_captures(
    tmp_path: Path,
) -> None:
    """Legacy source discovery reads live_file_citations only (excludes retired & null captures)."""
    from cruxible_client.contracts.write import RetireChange, SelfEvidence
    from cruxible_core.service.discovery.source_reads import (
        list_registered_sources,
        list_unregistered_cited_source_ids,
    )

    instance, keys = _seed_family_admitting_world(tmp_path)
    legacy_body = b"legacy cited content\n"
    out = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=(
                SetChange(
                    subject=f"{KIND}/legacy-only",
                    field="title",
                    value="Legacy",
                    evidence=_whole_file_obs("legacy-a", legacy_body),
                ),
            ),
            because="seed legacy unregistered citation",
        ),
        caller=_caller(keys),
    )
    assert out.status == "accepted", out
    assert list_unregistered_cited_source_ids(instance, instance.accepted_coordinate()) == (
        "legacy-a",
    )

    # Retire the only Claim citing legacy-a -> must disappear immediately from unregistered IDs.
    ret = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=(RetireChange(target=f"{KIND}/legacy-only#title"),),
            because="retire legacy claim",
        ),
        caller=_caller(keys),
    )
    assert ret.status == "accepted", ret
    assert list_unregistered_cited_source_ids(instance, instance.accepted_coordinate()) == ()

    def _add_self_captures(start: int, count: int) -> None:
        changes = tuple(
            SetChange(
                subject=f"{KIND}/self-{i:04d}",
                field="title",
                value=f"Self {i}",
                evidence=SelfEvidence(self=f"note-{i}"),
            )
            for i in range(start, start + count)
        )
        res = service_playbill_write(
            instance,
            request=WriteRequest(changes=changes, because=f"seed {count} self-evidenced claims"),
            caller=_caller(keys),
        )
        assert res.status == "accepted", res

    from tests.test_scale._counters import counting, trace_sqlite

    def _measure_steps() -> tuple[int, int]:
        coord = instance.accepted_coordinate()
        # Warm the projection cache before measuring the read queries.
        assert list_unregistered_cited_source_ids(instance, coord) == ()
        with counting(tmp_path) as win_unreg:
            assert list_unregistered_cited_source_ids(instance, coord) == ()
        with counting(tmp_path) as win_reg:
            rows, _ = list_registered_sources(
                instance, coord, source_class="workspace", cited_only=True
            )
            assert rows == ()
        return win_unreg.counts["sql_vm_steps"], win_reg.counts["sql_vm_steps"]

    with trace_sqlite(tmp_path):
        _add_self_captures(0, 12)
        unreg_12, reg_12 = _measure_steps()
        assert unreg_12 > 0 and reg_12 > 0, (unreg_12, reg_12)
        _add_self_captures(12, 120)
        unreg_132, reg_132 = _measure_steps()
        assert unreg_132 == unreg_12, (unreg_12, unreg_132)
        assert reg_132 == reg_12, (reg_12, reg_132)


def test_cli_sdk_skip_retired_v1_file_mixed_page_oid_and_reclassified_remote_scope(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Cover CLI/SDK retired-file upload avoidance, multi-page OID skew, and remote scope."""
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from click.testing import CliRunner

    from cruxible_client import Cruxible
    from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage
    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_client.contracts.sources import (
        RemoteSourceSpec,
        SourceListItem,
        SourceListResponse,
        WorkspaceSourceSpec,
    )
    from cruxible_client.contracts.write import (
        RetireChange,
        SetChange,
        WriteRequest,
        WriteSourceRegistration,
    )
    from cruxible_core.cli.main import cli
    from cruxible_core.service.discovery.coverage import service_resolve_playbill_coverage
    from cruxible_core.service.discovery.next import (
        NextRequest,
        NextWorkspaceObservation,
        service_playbill_next,
    )
    from cruxible_core.service.discovery.source_reads import (
        list_registered_sources,
        list_unregistered_cited_source_ids,
        source_by_id,
    )
    from cruxible_core.service.read_refusals import resolve_read_coordinate

    eval_time = datetime.now(UTC)
    inst_dir = tmp_path / "inst"
    inst_dir.mkdir()
    instance, keys = _seed_family_admitting_world(inst_dir)

    ws_dir = tmp_path / "ws"
    (ws_dir / ".cruxible").mkdir(parents=True)
    (ws_dir / "docs").mkdir(parents=True)
    legacy_bytes = b"elevenbytes"
    ws_b_bytes = b"beta existing file\n"
    (ws_dir / "docs" / "legacy.md").write_bytes(legacy_bytes)
    (ws_dir / "docs" / "b.md").write_bytes(ws_b_bytes)
    (ws_dir / ".cruxible" / "files.yaml").write_text(
        "format: cruxible-sources-v1\n"
        "sources:\n"
        "  legacy-a:\n"
        "    class: workspace\n"
        "    path: docs/legacy.md\n"
        "  ws-b:\n"
        "    class: workspace\n"
        "    path: docs/b.md\n"
    )

    # 1. Cite legacy-a then retire the only Claim citing it; leave its 11-byte file in v1 catalog.
    out = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=(
                SetChange(
                    subject=f"{KIND}/leg1",
                    field="title",
                    value="L",
                    evidence=_whole_file_obs("legacy-a", legacy_bytes),
                ),
            ),
            because="seed legacy-a",
        ),
        caller=_caller(keys),
    )
    assert out.status == "accepted", out
    ret = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=(RetireChange(target=f"{KIND}/leg1#title"),),
            because="retire legacy-a claim",
        ),
        caller=_caller(keys),
    )
    assert ret.status == "accepted", ret

    coverage_uploads: list[str] = []

    class LiveClient:
        def head(self, _instance_id: str, *, at: Any = None) -> Any:
            coord = resolve_read_coordinate(instance, at=at)
            return SimpleNamespace(coordinate=AcceptedCoordinate.from_internal(coord))

        def whoami(self, _instance_id: str) -> Any:
            coord = instance.accepted_coordinate()
            return SimpleNamespace(coordinate=AcceptedCoordinate.from_internal(coord))

        def list_sources(
            self,
            _instance_id: str,
            *,
            source_class: Any = None,
            include_retired: bool = False,
            cited_only: bool = False,
            source_id: str | None = None,
            source_ids: Any = None,
            after: str | None = None,
            limit: int = 200,
            at: str | None = None,
        ) -> SourceListResponse:
            coord = resolve_read_coordinate(instance, at=at)
            if source_id is not None:
                found = source_by_id(
                    instance,
                    coord,
                    source_id=source_id,
                    source_class=source_class,
                    include_retired=include_retired,
                )
                items = (
                    (SourceListItem(source=found[0], artifact_digest=found[1]),)
                    if found is not None
                    else ()
                )
                return SourceListResponse(git_oid=coord.git_oid, items=items)
            rows, next_cursor = list_registered_sources(
                instance,
                coord,
                source_class=source_class,
                include_retired=include_retired,
                cited_only=cited_only,
                after=after,
                limit=limit,
            )
            unregistered = (
                list_unregistered_cited_source_ids(instance, coord)
                if cited_only and after is None and source_class in (None, "workspace")
                else ()
            )
            return SourceListResponse(
                git_oid=coord.git_oid,
                items=tuple(
                    SourceListItem(source=src, artifact_digest=digest) for src, digest in rows
                ),
                next_cursor=next_cursor,
                unregistered_cited_ids=unregistered,
            )

        def resolve_coverage(self, _instance_id: str, **kwargs: Any) -> Any:
            from cruxible_core.coverage.adapter import WorkingSourceObservation

            coverage_uploads.extend(
                str(item["source"]["identity"]) for item in kwargs["observations"]
            )
            obs = [WorkingSourceObservation.model_validate(item) for item in kwargs["observations"]]
            req_at = kwargs.get("at")
            at_oid = req_at.git_oid if hasattr(req_at, "git_oid") else None
            at_coord = (
                AcceptedCoordinate.from_internal(resolve_read_coordinate(instance, at=at_oid))
                if at_oid is not None
                else None
            )
            result = service_resolve_playbill_coverage(
                instance,
                instance_id="inst_test",
                observations=obs,
                at=at_coord,
                only_observed_sources=bool(kwargs.get("only_observed_sources", False)),
            )
            return SimpleNamespace(
                coordinate=result.at,
                result=result.model_dump(mode="json"),
                observation_receipt=None,
            )

        def next(self, _instance_id: str, **kwargs: Any) -> Any:
            req_at = kwargs.get("at")
            at_oid = req_at.git_oid if hasattr(req_at, "git_oid") else req_at
            at_coord = (
                AcceptedCoordinate.from_internal(resolve_read_coordinate(instance, at=at_oid))
                if at_oid is not None
                else None
            )
            return service_playbill_next(
                instance,
                request=NextRequest(
                    evaluation_time=eval_time,
                    at=at_coord,
                    access_profile=kwargs["access_profile"],
                    workspace_observation=NextWorkspaceObservation.model_validate(
                        kwargs["workspace_observation"]
                    ),
                ),
            )

    live_client = LiveClient()

    # SDK cx.next() must send 0 files to /coverage/resolve for retired legacy-a.
    from cruxible_client.authoring.sdk_types import AccessProfile

    cx = Cruxible(
        client=live_client,  # type: ignore[arg-type]
        instance_id="inst_test",
        workspace=ws_dir,
        access_profile=AccessProfile(
            profile_id="sdk",
            permitted_access_classes=("instance", "public"),
            disclose_restricted_existence=False,
        ),
        clock=lambda: eval_time,
    )
    cx.next()
    assert coverage_uploads == [], coverage_uploads

    # CLI `cruxible next` must also send 0 files to /coverage/resolve for retired legacy-a.
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: live_client)
    monkeypatch.chdir(ws_dir)
    cli_res = CliRunner().invoke(
        cli,
        [
            "--server-url",
            "https://next.example.test",
            "--instance-id",
            "inst_test",
            "next",
            "--evaluation-time",
            eval_time.isoformat(),
        ],
    )
    assert cli_res.exit_code == 0, cli_res.output
    assert coverage_uploads == [], coverage_uploads

    # 2. Reclassify legacy-a as remote at head while keeping its local catalog entry;
    #    scoped only_source_ids=("legacy-a",) must NOT read or upload the old local file!
    reclass = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=(
                SetChange(
                    subject=f"{KIND}/wsb",
                    field="title",
                    value="B",
                    evidence=_whole_file_obs("ws-b", ws_b_bytes),
                ),
            ),
            sources=(
                WriteSourceRegistration(
                    source_id="legacy-a",
                    spec=RemoteSourceSpec(uri="https://example.com/legacy-a", provider="web.fetch"),
                ),
                WriteSourceRegistration(
                    source_id="ws-b",
                    spec=WorkspaceSourceSpec(root="default", path="docs/b.md"),
                ),
            ),
            because="reclassify legacy-a as remote and cite ws-b",
        ),
        caller=_caller(keys),
    )
    assert reclass.status == "accepted", reclass
    coord_a = AcceptedCoordinate.from_internal(instance.accepted_coordinate())

    coverage_uploads.clear()
    scoped_remote_obs, _ = observe_next_workspace_with_coverage(
        live_client,  # type: ignore[arg-type]
        "inst_test",
        ws_dir,
        only_source_ids=("legacy-a",),
    )
    assert coverage_uploads == [], coverage_uploads
    assert scoped_remote_obs.get("source_observations") in (None, [])

    # 3. Mixed-generation multi-page listing (page 1 at A, page 2 at B after retiring ws-b):
    #    read_governed_sources detects OID skew, omits observed_roots, and emits 0 false gone rows,
    #    even when a stale local v1 catalog points ws-b to an obsolete 1-byte file!
    ret_b = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=(RetireChange(target=f"{KIND}/wsb#title"),),
            because="retire ws-b at gen B",
        ),
        caller=_caller(keys),
    )
    assert ret_b.status == "accepted", ret_b
    coord_b = AcceptedCoordinate.from_internal(instance.accepted_coordinate())

    class TornPageClient(LiveClient):
        def list_sources(
            self,
            _instance_id: str,
            *,
            after: str | None = None,
            **kwargs: Any,
        ) -> SourceListResponse:
            if after is None:
                return SourceListResponse(
                    git_oid=coord_a.git_oid,
                    items=(),
                    next_cursor="Source:page-2",
                    unregistered_cited_ids=(),
                )
            return SourceListResponse(
                git_oid=coord_b.git_oid,
                items=(),
                next_cursor=None,
            )

    # Pure governed workspace AND stale v1 catalog pointing ws-b to an obsolete 1-byte file.
    no_cat_ws = tmp_path / "ws_no_cat"
    no_cat_ws.mkdir()
    stale_v1_ws = tmp_path / "ws_stale_v1"
    (stale_v1_ws / ".cruxible").mkdir(parents=True)
    (stale_v1_ws / "obsolete.md").write_bytes(b"x")
    (stale_v1_ws / ".cruxible" / "files.yaml").write_text(
        "format: cruxible-sources-v1\n"
        "sources:\n"
        "  ws-b:\n"
        "    class: workspace\n"
        "    path: obsolete.md\n"
    )
    for ws_case in (no_cat_ws, stale_v1_ws):
        coverage_uploads.clear()
        torn_obs, torn_coord = observe_next_workspace_with_coverage(
            TornPageClient(),  # type: ignore[arg-type]
            "inst_test",
            ws_case,
            coordinate=coord_a,
        )
        assert torn_coord is None
        assert coverage_uploads == [], (ws_case, coverage_uploads)
        assert "observed_roots" not in torn_obs
        assert "source_observations" not in torn_obs
        torn_res = service_playbill_next(
            instance,
            request=NextRequest(
                evaluation_time=eval_time,
                at=coord_a,
                access_profile={"profile_id": "test", "permitted_access_classes": ["instance"]},
                workspace_observation=NextWorkspaceObservation.model_validate(torn_obs),
            ),
        )
        assert not any(
            item.reason == "citation_drifted" and item.detail.get("drift_state") == "gone"
            for item in torn_res.items
        ), (ws_case, torn_res.items)

    # 4. Supplied observation=observe_next_workspace(...) + only_source_ids=("legacy-a",) after
    #    legacy-a was reclassified remote must STILL drop legacy-a and upload 0 local bytes!
    from cruxible_client.authoring.workspace import observe_next_workspace

    coverage_uploads.clear()
    supplied_obs = observe_next_workspace(ws_dir, skip_uncited_v1_sources=False)
    filtered_remote_obs, _ = observe_next_workspace_with_coverage(
        live_client,  # type: ignore[arg-type]
        "inst_test",
        ws_dir,
        observation=supplied_obs,
        only_source_ids=("legacy-a",),
    )
    assert coverage_uploads == [], coverage_uploads
    assert filtered_remote_obs.get("source_observations") == []

    # 5. 501-ID scope where batch 1 resolves ws-b and batch 2 throws: partial governed_resolved_ids
    #    must be cleared so local fallback still uploads ws-b cleanly!
    class PartialBatchFailureClient(LiveClient):
        def __init__(self) -> None:
            self.calls = 0

        def list_sources(
            self,
            _instance_id: str,
            *,
            source_ids: Any = None,
            **kwargs: Any,
        ) -> SourceListResponse:
            self.calls += 1
            if self.calls == 1:
                coord = resolve_read_coordinate(instance, at=coord_a.git_oid)
                found = source_by_id(instance, coord, source_id="ws-b")
                assert found is not None
                return SourceListResponse(
                    git_oid=coord.git_oid,
                    items=(SourceListItem(source=found[0], artifact_digest=found[1]),),
                )
            raise RuntimeError("second batch failed")

    many_ids = ("ws-b", *(f"z-filler-{i:04d}" for i in range(500)))
    coverage_uploads.clear()
    partial_obs, _ = observe_next_workspace_with_coverage(
        PartialBatchFailureClient(),  # type: ignore[arg-type]
        "inst_test",
        ws_dir,
        coordinate=coord_a,
        only_source_ids=many_ids,
    )
    assert coverage_uploads == ["ws-b"], coverage_uploads
    partial_res = service_playbill_next(
        instance,
        request=NextRequest(
            evaluation_time=eval_time,
            at=coord_a,
            access_profile={"profile_id": "test", "permitted_access_classes": ["instance"]},
            workspace_observation=NextWorkspaceObservation.model_validate(partial_obs),
        ),
    )
    assert not any(
        item.reason in {"citation_source_unobserved", "citation_drifted"}
        for item in partial_res.items
    ), partial_res.items

    # 6. Older daemon response omitting `unregistered_cited_ids` (`None`): SDK cx.next() falls back
    #    to local v1 catalog so live legacy citations are NOT silently dropped as unobserved!
    live_leg_out = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=(
                SetChange(
                    subject=f"{KIND}/live-leg",
                    field="title",
                    value="Live Legacy",
                    evidence=_whole_file_obs("live-legacy", legacy_bytes),
                ),
            ),
            because="seed live unregistered legacy citation",
        ),
        caller=_caller(keys),
    )
    assert live_leg_out.status == "accepted", live_leg_out
    (ws_dir / ".cruxible" / "files.yaml").write_text(
        "format: cruxible-sources-v1\n"
        "sources:\n"
        "  live-legacy:\n"
        "    class: workspace\n"
        "    path: docs/legacy.md\n"
    )

    class Pre072Client(LiveClient):
        def list_sources(
            self,
            _instance_id: str,
            *,
            source_class: Any = None,
            include_retired: bool = False,
            cited_only: bool = False,
            after: str | None = None,
            limit: int = 200,
            at: str | None = None,
        ) -> SourceListResponse:
            coord = resolve_read_coordinate(instance, at=at)
            rows, next_cursor = list_registered_sources(
                instance,
                coord,
                source_class=source_class,
                include_retired=include_retired,
                cited_only=cited_only,
                after=after,
                limit=limit,
            )
            # Older daemon omits unregistered_cited_ids (parses as None).
            return SourceListResponse(
                git_oid=coord.git_oid,
                items=tuple(
                    SourceListItem(source=src, artifact_digest=digest) for src, digest in rows
                ),
                next_cursor=next_cursor,
            )

    from cruxible_core.service.discovery.coverage import coverage_access_profile

    cov_profile = coverage_access_profile()
    coverage_uploads.clear()
    cx_old = Cruxible(
        client=Pre072Client(),  # type: ignore[arg-type]
        instance_id="inst_test",
        workspace=ws_dir,
        access_profile=AccessProfile(
            profile_id=cov_profile.profile_id,
            permitted_access_classes=cov_profile.permitted_access_classes,
            disclose_restricted_existence=cov_profile.disclose_restricted_existence,
        ),
        clock=lambda: eval_time,
    )
    old_page = cx_old.next()
    assert coverage_uploads == ["live-legacy"], coverage_uploads
    assert not any(
        item.reason in {"citation_source_unobserved", "citation_drifted"} for item in old_page.items
    ), old_page.items

    # 7. Patch-series wire compat: default `include_unregistered_cited=False` (v0.7.1 client)
    #    omits `unregistered_cited_ids` from JSON; opt-in `True` emits it even when empty.
    v071_payload = SourceListResponse(git_oid=coord_a.git_oid, items=()).model_dump(mode="json")
    assert "unregistered_cited_ids" not in v071_payload
    v072_payload = SourceListResponse(
        git_oid=coord_a.git_oid, items=(), unregistered_cited_ids=()
    ).model_dump(mode="json")
    assert v072_payload["unregistered_cited_ids"] == []

    # 8. Batch 1 OID mismatch (B when pinned to A) aborts immediately before batch 2 runs.
    batch_calls = 0

    class SkewedBatchClient(LiveClient):
        def list_sources(
            self,
            _instance_id: str,
            *,
            source_ids: Any = None,
            **kwargs: Any,
        ) -> SourceListResponse:
            nonlocal batch_calls
            batch_calls += 1
            if batch_calls == 1:
                return SourceListResponse(git_oid=coord_b.git_oid, items=())
            raise RuntimeError("batch 2 must not be requested after batch 1 OID skew")

    coverage_uploads.clear()
    skew_obs, skew_coord = observe_next_workspace_with_coverage(
        SkewedBatchClient(),  # type: ignore[arg-type]
        "inst_test",
        ws_dir,
        coordinate=coord_a,
        only_source_ids=many_ids,
    )
    assert batch_calls == 1
    assert skew_coord is None
    assert coverage_uploads == []
    assert "observed_roots" not in skew_obs
    assert "source_observations" not in skew_obs
