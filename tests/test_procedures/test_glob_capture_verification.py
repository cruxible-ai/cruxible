"""Focused regression tests for workspace.files glob Capture verification, reading, and citation."""

from __future__ import annotations

import base64
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.capture_reads import CaptureReadRequest
from cruxible_client.contracts.captures import (
    ProviderInvocationCaptureEvidence,
    parse_capture_envelope,
)
from cruxible_client.contracts.get_reads import GetRequest
from cruxible_client.contracts.operational_reads import capture_handle
from cruxible_client.contracts.proposal_models import AuthenticatedActor
from cruxible_client.contracts.write import (
    AddChange,
    CaptureEvidence,
    CreateChange,
    WriteRequest,
)
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.authoring.write_verbs import WriteCaller, service_playbill_write
from cruxible_core.service.discovery.get import service_playbill_get
from cruxible_core.service.evidence.capture_reads import (
    CaptureReadInvalid,
    service_read_playbill_capture,
    verify_accepted_capture,
)
from cruxible_core.service.procedures.procedure_runs import (
    LineRunRequest,
    service_run_playbill_line,
)
from cruxible_core.storage.cas import BodyAccessContext
from tests.support.operation_world import NOW, actor, author_line, author_procedure
from tests.support.procedures import procedure_limits, procedure_spec
from tests.support.runbooks import readers, runbook_world
from tests.test_procedures.test_claims_value_upsert import AFFECTED, CAPTURE, COMPONENT, KIND
from tests.test_procedures.test_completeness_transfer import _Clock

FULL_ACCESS = BodyAccessContext(
    principal_id="glob-verify-test",
    can_read_body=True,
    can_read_restricted=True,
)
OWNER_CALLER = WriteCaller(
    actor=AuthenticatedActor(actor_id="owner"),
    may_activate=True,
    may_approve=True,
)


def _glob_runbook_world(
    tmp_path: Path, *, glob: str = "data/*.json", max_files: int = 20
) -> tuple[PlaybillInstance, Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    instance, root = runbook_world(tmp_path)
    glob_spec = procedure_spec(
        "test.glob_read",
        reference_text=True,
        input={},
        output={"documents": f"list<capture<{CAPTURE}>>{{max_items: 1000}}"},
        returns={"fields": {"documents": "$steps.docs.captures"}},
        params={"glob": "string{min_len: 1, max_len: 64}"},
        slots={"fetch": {"capability": "workspace.files@1"}},
        hard_caps=procedure_limits(provider_calls=4, capture_bytes=262144),
        steps=[
            {
                "call": "docs",
                "slot": "fetch",
                "captures": {"captures": CAPTURE},
                "input": {
                    "logical_source": "commerce.production.orders",
                    "glob": "$params.glob",
                    "max_files": max_files,
                },
            },
        ],
    )
    author_procedure(instance, glob_spec)
    author_line(
        instance,
        name="test.glob-line",
        procedure="test.glob_read",
        parameters={"glob": glob},
        max_authority="observe",
        label="glob",
    )
    return instance, root


def _run_glob(instance: PlaybillInstance, root: Path, *, minutes: int = 1) -> Any:
    served = readers(instance, root)
    state = service_run_playbill_line(
        instance,
        path_identity_digest="test.glob-line",
        request=LineRunRequest(line="test.glob-line"),
        actor_context=actor(),
        caller_rung=3,
        daemon_clock=_Clock(NOW + timedelta(minutes=minutes)),
        provider_runtime_operator=served["provider_runtime_operator"],
        workspace_file_reader=served["workspace_file_reader"],
    )
    assert state.status == "succeeded", state.terminal
    return state


def _cas_path(instance: PlaybillInstance, digest: str) -> Path:
    hex_digest = digest.removeprefix("sha256:")
    return instance.root / "cas" / "sha256" / hex_digest[:2] / hex_digest


def test_fresh_uncited_glob_captures_verify_read_and_back_external_citations(
    tmp_path: Path,
) -> None:
    instance, root = _glob_runbook_world(tmp_path)
    payload_a = json.dumps(
        {"entries": [{"purl": "pkg:pypi/a@1", "cve": "CVE-2026-9999"}], "count": 1}
    ).encode()
    payload_b = json.dumps(
        {"entries": [{"purl": "pkg:pypi/b@1", "cve": "CVE-2026-9999"}], "count": 1}
    ).encode()
    (root / "data" / "doc.json").write_bytes(payload_a)
    (root / "data" / "other.json").write_bytes(payload_b)

    state = _run_glob(instance, root, minutes=1)
    assert isinstance(state.result, dict)
    digests = tuple(state.result["documents"])
    assert len(digests) == 2

    coord = instance.accepted_coordinate()
    expected_by_path = {"data/doc.json": payload_a, "data/other.json": payload_b}
    seen_paths: set[str] = set()
    for cap_digest in digests:
        verified = verify_accepted_capture(instance, coord, cap_digest, access=FULL_ACCESS)
        assert not isinstance(verified, str), verified
        rel_path = verified.envelope.source.coordinate["relative_path"]
        seen_paths.add(rel_path)

        # Read by full digest and by short CAP- handle while still uncited.
        for ref in (cap_digest, capture_handle(cap_digest)):
            read_res = service_read_playbill_capture(
                instance,
                request=CaptureReadRequest(capture_digest=ref),
                access=FULL_ACCESS,
            )
            assert read_res.status == "verified", read_res
            assert read_res.material is not None
            assert read_res.material.body_access is not None
            assert (
                base64.b64decode(read_res.material.body_access.body_base64)
                == expected_by_path[rel_path]
            )
    assert seen_paths == {"data/doc.json", "data/other.json"}

    # Cite one fresh uncited glob Capture across two distinct business Subjects.
    shared_cap = digests[0]
    created = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Create subjects to cite a fresh glob Capture",
            changes=(
                CreateChange(
                    label="evt-1", subject_kind=COMPONENT, key={"purl": "pkg:pypi/evt1@1"}
                ),
                CreateChange(
                    label="evt-2", subject_kind=COMPONENT, key={"purl": "pkg:pypi/evt2@1"}
                ),
                CreateChange(label="cve-9999", subject_kind=KIND, key={"cve_id": "CVE-2026-9999"}),
            ),
            accept="if_allowed",
        ),
        caller=OWNER_CALLER,
    )
    assert created.status == "accepted", created
    sub_e1, sub_e2, sub_cve = [change.subject for change in created.changes]

    cited = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Two distinct subjects citing one fresh glob Capture",
            changes=(
                AddChange(
                    subject=sub_e1,
                    field=AFFECTED,
                    value=sub_cve,
                    evidence=CaptureEvidence(capture=shared_cap),
                ),
                AddChange(
                    subject=sub_e2,
                    field=AFFECTED,
                    value=sub_cve,
                    evidence=CaptureEvidence(capture=shared_cap),
                ),
            ),
            accept="if_allowed",
        ),
        caller=OWNER_CALLER,
    )
    assert cited.status == "accepted", cited
    assert len(cited.changes) == 2

    # Card and read continue to verify after acceptance and after reopening the instance.
    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    card = service_playbill_get(
        reopened,
        request=GetRequest(
            ref=f"Capture:{shared_cap}",
            detail="summary",
            evaluation_time=NOW + timedelta(minutes=3),
        ),
        access=FULL_ACCESS,
    ).card
    assert card is not None
    assert card.citing_total == 2  # type: ignore[union-attr]
    assert card.status == "available"  # type: ignore[union-attr]

    after_read = service_read_playbill_capture(
        reopened,
        request=CaptureReadRequest(capture_digest=shared_cap),
        access=FULL_ACCESS,
    )
    assert after_read.status == "verified", after_read


def test_glob_capture_fails_closed_when_manifest_entries_or_body_are_missing_or_corrupt(
    tmp_path: Path,
) -> None:
    # 1. Missing manifest entries body fails verification, read, and external citation.
    inst_missing, root_missing = _glob_runbook_world(tmp_path / "missing-entries")
    (root_missing / "data" / "doc.json").write_bytes(b'{"entries":[],"count":0}\n')
    state = _run_glob(inst_missing, root_missing, minutes=1)
    cap_digest = state.result["documents"][0]
    coord = inst_missing.accepted_coordinate()

    # Warm verification first (populates _MANIFEST_INDEX_CACHE).
    assert not isinstance(
        verify_accepted_capture(inst_missing, coord, cap_digest, access=FULL_ACCESS), str
    )

    env = parse_capture_envelope(inst_missing.body_store().read(cap_digest, access=FULL_ACCESS))
    assert isinstance(env.production_evidence, ProviderInvocationCaptureEvidence)
    resolver = inst_missing.capture_verification_context()
    resolved = resolver.producer_receipt(
        env.production_evidence.invocation_receipt_digest, run_id=state.run_id
    )
    assert resolved is not None and resolved.source_read_manifest is not None  # type: ignore[union-attr]
    entries_digest = resolved.source_read_manifest.entries_digest  # type: ignore[union-attr]

    _cas_path(inst_missing, entries_digest).unlink()
    with pytest.raises(CaptureReadInvalid):
        verify_accepted_capture(inst_missing, coord, cap_digest, access=FULL_ACCESS)
    with pytest.raises(CaptureReadInvalid):
        service_read_playbill_capture(
            inst_missing,
            request=CaptureReadRequest(capture_digest=cap_digest),
            access=FULL_ACCESS,
        )

    created = service_playbill_write(
        inst_missing,
        request=WriteRequest(
            because="Create subject for damaged-manifest citation test",
            changes=(
                CreateChange(label="c1", subject_kind=COMPONENT, key={"purl": "pkg:pypi/c1@1"}),
                CreateChange(label="v1", subject_kind=KIND, key={"cve_id": "CVE-2026-0001"}),
            ),
            accept="if_allowed",
        ),
        caller=OWNER_CALLER,
    )
    sub_c1, sub_v1 = [change.subject for change in created.changes]
    refused_write = service_playbill_write(
        inst_missing,
        request=WriteRequest(
            because="Attempt to cite glob Capture whose manifest entries were deleted",
            changes=(
                AddChange(
                    subject=sub_c1,
                    field=AFFECTED,
                    value=sub_v1,
                    evidence=CaptureEvidence(capture=cap_digest),
                ),
            ),
            accept="if_allowed",
        ),
        caller=OWNER_CALLER,
    )
    assert refused_write.status == "refused", refused_write

    # 2. Corrupted manifest entries body fails verification and read closed.
    inst_corrupt, root_corrupt = _glob_runbook_world(tmp_path / "corrupt-entries")
    (root_corrupt / "data" / "doc.json").write_bytes(b'{"entries":[],"count":0,"v":2}\n')
    state_c = _run_glob(inst_corrupt, root_corrupt, minutes=1)
    cap_c = state_c.result["documents"][0]
    coord_c = inst_corrupt.accepted_coordinate()
    env_c = parse_capture_envelope(inst_corrupt.body_store().read(cap_c, access=FULL_ACCESS))
    assert isinstance(env_c.production_evidence, ProviderInvocationCaptureEvidence)
    res_c = inst_corrupt.capture_verification_context().producer_receipt(
        env_c.production_evidence.invocation_receipt_digest, run_id=state_c.run_id
    )
    assert res_c is not None and res_c.source_read_manifest is not None  # type: ignore[union-attr]
    entries_c = _cas_path(inst_corrupt, res_c.source_read_manifest.entries_digest)  # type: ignore[union-attr]
    entries_c.chmod(0o600)
    entries_c.write_bytes(b"corrupted-manifest-entries")
    with pytest.raises(CaptureReadInvalid):
        verify_accepted_capture(inst_corrupt, coord_c, cap_c, access=FULL_ACCESS)
    with pytest.raises(CaptureReadInvalid):
        service_read_playbill_capture(
            inst_corrupt,
            request=CaptureReadRequest(capture_digest=cap_c),
            access=FULL_ACCESS,
        )

    # 3. Missing committed file body fails closed as body_unavailable after damage detection.
    inst_body, root_body = _glob_runbook_world(tmp_path / "missing-body")
    (root_body / "data" / "doc.json").write_bytes(b'{"entries":[],"count":0,"v":3}\n')
    state_b = _run_glob(inst_body, root_body, minutes=1)
    cap_b = state_b.result["documents"][0]
    coord_b = inst_body.accepted_coordinate()
    env_b = parse_capture_envelope(inst_body.body_store().read(cap_b, access=FULL_ACCESS))
    _cas_path(inst_body, env_b.commitment.digest).unlink()
    assert inst_body.body_store().verify(env_b.commitment.digest) is False
    assert (
        verify_accepted_capture(inst_body, coord_b, cap_b, access=FULL_ACCESS) == "body_unavailable"
    )
    body_read = service_read_playbill_capture(
        inst_body,
        request=CaptureReadRequest(capture_digest=cap_b),
        access=FULL_ACCESS,
    )
    assert body_read.status == "unavailable"
    assert body_read.reason == "body_unavailable"


def test_batched_glob_lands_manifest_entries_once_and_reuses_without_extra_landings(
    tmp_path: Path,
) -> None:
    instance, root = _glob_runbook_world(tmp_path, glob="batch/*.json", max_files=25)
    batch_dir = root / "batch"
    batch_dir.mkdir(parents=True, exist_ok=True)
    for i in range(12):
        (batch_dir / f"f{i:02d}.json").write_bytes(
            json.dumps({"entries": [], "count": 0, "idx": i}).encode()
        )

    first = _run_glob(instance, root, minutes=1)
    assert len(first.result["documents"]) == 12
    assert len(first.source_observations) == 12
    assert len({obs.source_read_manifest_digest for obs in first.source_observations}) == 1
    manifest = first.source_observations[0].source_read_manifest
    assert manifest is not None and manifest.entry_count == 12

    landings = instance.body_store().landings
    head_after_first = landings.head()
    assert landings.present(
        manifest.entries_digest,
        identity=head_after_first.identity,
        sequence=head_after_first.sequence,
    )

    # Unchanged repeat glob reuses the landed manifest entries body with zero new landings.
    second = _run_glob(instance, root, minutes=5)
    assert second.source_observations[0].source_read_manifest is not None
    assert (
        second.source_observations[0].source_read_manifest.entries_digest == manifest.entries_digest
    )
    assert landings.head() == head_after_first


def test_acceptance_durability_barrier_flushes_glob_manifest_entries_before_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance flushes the shared glob manifest entries CAS body once before main
    moves even on the per-file os.fsync fallback (filesystem-wide syncfs disabled)."""

    import os
    import stat
    from collections import Counter

    from cruxible_core.ledger.git import GitLedger
    from cruxible_core.storage import cas
    from cruxible_core.storage.cas import ContentAddressedBodyStore

    instance, root = _glob_runbook_world(tmp_path, glob="batch/*.json", max_files=10)
    batch_dir = root / "batch"
    batch_dir.mkdir(parents=True, exist_ok=True)
    (batch_dir / "a.json").write_bytes(b'{"entries":[],"count":0,"f":"a"}\n')
    (batch_dir / "b.json").write_bytes(b'{"entries":[],"count":0,"f":"b"}\n')

    state = _run_glob(instance, root, minutes=1)
    digests = tuple(state.result["documents"])
    assert len(digests) == 2
    manifest = state.source_observations[0].source_read_manifest
    assert manifest is not None
    entries_digest = manifest.entries_digest

    store = instance.body_store()
    # Glob execution writes entries best-effort (no non-acceptance fsync).
    assert entries_digest not in store._durable  # noqa: SLF001

    created = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Create subjects for glob acceptance barrier test",
            changes=(
                CreateChange(label="c1", subject_kind=COMPONENT, key={"purl": "pkg:pypi/c1@1"}),
                CreateChange(label="c2", subject_kind=COMPONENT, key={"purl": "pkg:pypi/c2@1"}),
                CreateChange(label="v1", subject_kind=KIND, key={"cve_id": "CVE-2026-0001"}),
            ),
            accept="if_allowed",
        ),
        caller=OWNER_CALLER,
    )
    assert created.status == "accepted", created
    sub_c1, sub_c2, sub_v1 = [change.subject for change in created.changes]

    flushed_inodes: Counter[tuple[int, int]] = Counter()
    covered_digests: set[str] = set()
    observations: list[tuple[bool, int]] = []
    real_fsync = os.fsync
    real_barrier = ContentAddressedBodyStore.flush_cited
    real_main = GitLedger.compare_and_set_main
    in_barrier = False

    def spy_fsync(fd: int) -> None:
        if in_barrier:
            meta = os.fstat(fd)
            if stat.S_ISREG(meta.st_mode):
                flushed_inodes[(meta.st_dev, meta.st_ino)] += 1
        real_fsync(fd)

    def spy_barrier(self: Any, to_flush: Any, **kwargs: Any) -> Any:
        nonlocal in_barrier
        covered_digests.update(to_flush)
        in_barrier = True
        try:
            return real_barrier(self, to_flush, **kwargs)
        finally:
            in_barrier = False

    def spy_main(self: Any, oid: str, *, expected_oid: str) -> bool:
        entries_stat = _cas_path(instance, entries_digest).stat()
        observations.append(
            (
                entries_digest in store._durable,  # noqa: SLF001
                flushed_inodes[(entries_stat.st_dev, entries_stat.st_ino)],
            )
        )
        return real_main(self, oid, expected_oid=expected_oid)

    monkeypatch.setattr(cas, "_sync_filesystem", lambda _fd: False)
    monkeypatch.setattr(os, "fsync", spy_fsync)
    monkeypatch.setattr(ContentAddressedBodyStore, "flush_cited", spy_barrier)
    monkeypatch.setattr(GitLedger, "compare_and_set_main", spy_main)

    cited = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Cite two glob Captures from one batched manifest",
            changes=(
                AddChange(
                    subject=sub_c1,
                    field=AFFECTED,
                    value=sub_v1,
                    evidence=CaptureEvidence(capture=digests[0]),
                ),
                AddChange(
                    subject=sub_c2,
                    field=AFFECTED,
                    value=sub_v1,
                    evidence=CaptureEvidence(capture=digests[1]),
                ),
            ),
            accept="if_allowed",
        ),
        caller=OWNER_CALLER,
    )
    assert cited.status == "accepted", cited
    assert entries_digest in covered_digests
    # Before main moved: entries_digest was marked durable and fsynced exactly once.
    assert observations == [(True, 1)]
