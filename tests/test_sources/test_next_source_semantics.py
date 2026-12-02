"""Slice 3 tests: Cloud/headless `next` observation semantics and incremental snapshot drift."""

from __future__ import annotations

import base64
import hashlib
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
    assert all((rows.SNAPSHOT_SOURCE, "spec-md") not in batch for batch in derived_keys)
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
        measurements.append((derived_keys, cas_reads[0], len(drifted)))

    # Identical O(citing claims of target-snap) work at both 5 and 50 unrelated sources:
    assert measurements == [
        ({(rows.SNAPSHOT_SOURCE, "target-snap")}, 1, 1),
        ({(rows.SNAPSHOT_SOURCE, "target-snap")}, 1, 1),
    ]
