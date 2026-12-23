"""Multi-file ``next`` / ``coverage`` scale guard and Tier 1 surface performance laws.

Closes the blind spot in ``test_scale_guard.py`` (where ``read.next.workspace_sources``
passes ``source_observations=()`` and ``read.coverage.workspace_sources`` observes one
file, ``F=1``) by scaling cited workspace files ``F`` ten-fold (``F=6`` vs ``F=60``),
mixing:

- ``whole=True`` whole-file citations;
- exact-byte anchor selection citations;
- non-workspace ``self_source`` Captures (``R = F``); and
- retired workspace selection Captures (``F // 3``).

Measures deterministic, hardware-independent ``python_calls`` and ``payload_bytes``
(``_counters.py``) across:

- ``resolve_coverage_v3`` pure-Python scaling (fixed ``W`` linear in ``F``, plus an
  explicit regression check proving the guard rejects unindexed linear ``scanned``);
- served ``playbill_resolve_coverage`` (``only_observed_sources=True`` and ``False``);
- end-to-end client-observed ``observe_next_workspace_with_coverage`` -> ``POST /next``
  over exact ASGI wire bytes (``HttpPayloadCounter``);
- Tier 1 hot-loop reads (``orient``, ``get`` subject/claim, ``query``,
  ``backlinks --file``, bare ``next``, scoped ``next``); and
- concurrent cheap-read isolation (``/version``, ``/orient``, ``/get`` running beside
  multi-file ``POST /coverage/resolve`` over a live Unix-socket ``uvicorn`` server).

Known pre-existing whole-population export/wire costs stay pinned with strict
``xfail`` markers naming their roadmap owners:

- ``dev.roadmap_item/coverage-read-bound`` (unscoped ``coverage_rows`` SQL/envelope reads);
- ``dev.roadmap_item/coverage-overlay-payload-scoped-proofs`` (Cartesian ``F * W``
  scan-proof wire payload).
"""

from __future__ import annotations

import base64
import hashlib
import shutil
import socket
import tempfile
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from cruxible_client.authoring.selectors import WorkspaceFiles, source_content_for_observation
from cruxible_client.authoring.workspace import (
    observe_next_workspace,
    observe_next_workspace_with_coverage,
)
from cruxible_client.authoring.write_evidence import observe_evidence
from cruxible_client.contracts.authoring.models import (
    WorkingAnchorWindow,
    WorkingDigestCoordinate,
    WorkingSelectionObservation,
)
from cruxible_client.contracts.backlinks import BacklinksRequest
from cruxible_client.contracts.captures import foreign_source_capture_contract
from cruxible_client.contracts.compact_query import QueryRequest
from cruxible_client.contracts.get_reads import GetRequest
from cruxible_client.contracts.policies import (
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
)
from cruxible_client.contracts.write import FileEvidence, WriteRequest
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.coverage.contracts import CoverageAccessProfile, LogicalSourceIdentity
from cruxible_core.coverage.indexes import (
    evidence_citation_index_digest,
    working_occurrence_overlay_digest,
)
from cruxible_core.coverage.resolver import resolve_coverage_v3
from cruxible_core.coverage.workspace import bindings_from_mapping, observe_workspace
from cruxible_core.governance.keys import generate_client_principal_key
from cruxible_core.mcp.permissions import reset_permissions
from cruxible_core.runtime import playbill_api
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.app import create_app
from cruxible_core.server.credentials import reset_runtime_credential_store
from cruxible_core.server.registry import get_registry, reset_registry
from cruxible_core.service.discovery.next import NextRequest, NextWorkspaceObservation
from tests.core_support._coverage_support import (
    capture as cov_capture,
)
from tests.core_support._coverage_support import (
    index_v2 as cov_index_v2,
)
from tests.core_support._coverage_support import (
    manifest_v2 as cov_manifest_v2,
)
from tests.core_support._coverage_support import (
    overlay as cov_overlay,
)
from tests.core_support._coverage_support import (
    profile as cov_profile,
)
from tests.core_support._coverage_support import (
    request as cov_request,
)
from tests.core_support._coverage_support import (
    working as cov_working,
)
from tests.core_support._write_support import (
    CLAIM_TYPES,
    KIND,
    SELF_SOURCE,
    seed_write_vocabulary,
)
from tests.support.claim_types import claim_type as build_claim_type
from tests.test_scale._counters import (
    HttpPayloadCounter,
    counting,
    measure_python_calls,
    record_payload_bytes,
    serialized_payload_bytes,
    trace_sqlite,
)
from tests.test_scale._worlds import settle_advertisement
from tests.test_scale.test_scale_guard import RATIO, SLACK

F_SMALL = 6
F_LARGE = 60
SCALE_FACTOR = F_LARGE // F_SMALL  # 10x
LINEAR_CALL_MULTIPLIER = SCALE_FACTOR * 1.5  # 15x headroom over 10x linear; rejects 100x quadratic
LINEAR_PAYLOAD_MULTIPLIER = SCALE_FACTOR * 1.5
PER_PROOF_RATIO = 1.5  # rejects O(F^2*W) (~10x per proof) and O(F^2*W^2) (~100x per proof)
PYTHON_CALLS_SLACK = 512
PAYLOAD_BYTES_SLACK = 1024
CONCURRENT_CHEAP_READ_CEILING_S = 5.0

_ACCESS = CoverageAccessProfile(
    profile_id="scale-next-workspace",
    permitted_access_classes=("instance", "public"),
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


_OWNER_SCOPED_PROOFS = (
    "owner dev.roadmap_item/coverage-overlay-payload-scoped-proofs: "
    "WorkingOccurrenceOverlayV2 emits Cartesian F * W source_scan_proofs across all observed "
    "sources and exact_bytes commitments (coverage/indexes.py -> service/discovery/next.py)"
)


@dataclass
class MultiFileWorld:
    name: str
    file_count: int
    non_workspace_count: int
    retired_count: int
    instance_id: str
    workspace: Path
    source_ids: tuple[str, ...]
    rel_paths: tuple[str, ...]
    sample_subject: str
    sample_claim: str
    sample_cited_claim: str
    sample_source_id: str
    all_observations: tuple[Any, ...]
    single_observation: tuple[Any, ...]

    @property
    def instance(self) -> PlaybillInstance:
        return get_playbill_manager().get(self.instance_id)

    @property
    def root(self) -> Path:
        return self.instance.root


@dataclass
class MultiFileSession:
    state_root: Path
    small: MultiFileWorld
    large: MultiFileWorld


def _source_id(index: int) -> str:
    return f"ws.src_{index:03d}"


def _rel_path(index: int) -> str:
    return f"docs/source_{index:03d}.md"


def _write_catalog(workspace: Path, file_count: int) -> None:
    lines = [
        "tag: playbill-source-catalog-v1",
        "catalog_kind: portable",
        "entries:",
    ]
    for i in range(file_count):
        lines.extend(
            [
                f"  - name: {_source_id(i)}",
                f"    locator: {_rel_path(i)}",
            ]
        )
    catalog_dir = workspace / ".cruxible"
    catalog_dir.mkdir(parents=True, exist_ok=True)
    (catalog_dir / "files.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _build_world(base_dir: Path, *, name: str, file_count: int) -> MultiFileWorld:
    workspace = base_dir / f"workspace-{name}"
    (workspace / "docs").mkdir(parents=True, exist_ok=True)

    instance_id = f"inst_ws_{name}"
    registered = get_registry().create_governed_instance_with_id(instance_id)
    managed_root = Path(registered.record.location)
    owner = generate_client_principal_key(
        base_dir / f"custody-{name}",
        principal_id="operator",
        kind="ordinary",
        forbidden_roots=(managed_root,),
    )
    playbill_api.playbill_init(instance_id, principals=(owner.principal,))
    instance = get_playbill_manager().get(instance_id)

    source_ids = tuple(_source_id(i) for i in range(file_count))
    rel_paths = tuple(_rel_path(i) for i in range(file_count))
    contracts = tuple(foreign_source_capture_contract(sid) for sid in source_ids)
    admitted_contracts = (SELF_SOURCE.identity.name, *(c.identity.name for c in contracts))
    evidence_field = build_claim_type(
        f"{KIND}.evidence_note",
        allowed_subject_kinds=(KIND,),
        value_type={"type": "string"},
        cardinality="many",
        permitted_roles=("observation",),
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
            rules=(
                ClaimEvidenceAdmissionRule(
                    rule_id="workspace-and-self",
                    claim_roles=("observation",),
                    capture_contracts=admitted_contracts,
                    admission="direct",
                    subject_binding="exact_claim_subject",
                ),
            )
        ),
    )
    seed_write_vocabulary(
        instance,
        actor_id="operator",
        claim_types=(*CLAIM_TYPES, evidence_field),
        capture_contracts=contracts,
    )

    _write_catalog(workspace, file_count)
    for i in range(file_count):
        body = (
            f"# Source {i:03d}\n\n"
            f"live-sel-{i:03d}: verified selection line for source {i:03d}\n"
            f"hist-sel-{i:03d}: superseded historical clause {i:03d}\n"
        )
        (workspace / _rel_path(i)).write_text(body, encoding="utf-8")

    # One write batch creating F live workspace-cited Claims (half whole=True,
    # half selection), R = F non-workspace self-source Claims, and F // 3
    # workspace selection Claims that we retire immediately afterward.
    changes: list[dict[str, Any]] = []
    retired_count = file_count // 3
    for i in range(file_count):
        subj = f"{KIND}/item-{i:03d}"
        if i % 2 == 0:
            raw_bytes = (workspace / _rel_path(i)).read_bytes()
            digest = "sha256:" + hashlib.sha256(raw_bytes).hexdigest()
            ev: FileEvidence | None = FileEvidence(
                file=_rel_path(i),
                whole=True,
                observation=WorkingSelectionObservation(
                    source_id=_source_id(i),
                    coordinate=WorkingDigestCoordinate(
                        source_content_digest=digest,
                        source_byte_length=len(raw_bytes),
                    ),
                    source_content_base64=source_content_for_observation(raw_bytes),
                    selected_content_base64=base64.b64encode(raw_bytes).decode("ascii"),
                    selected_bytes_digest=digest,
                    selector=WorkingAnchorWindow(
                        anchor="(whole file)",
                        start_byte=0,
                        end_byte=len(raw_bytes),
                        observed_occurrence_count=1,
                        whole=True,
                    ),
                ),
            )
        else:
            ev = observe_evidence(
                FileEvidence(file=f"{_rel_path(i)}#live-sel-{i:03d}"), workspace=workspace
            )
        assert ev is not None
        changes.append({"op": "set", "subject": subj, "field": "title", "value": f"Item {i:03d}"})
        changes.append({"op": "set", "subject": subj, "field": "status", "value": "ready"})
        changes.append(
            {
                "op": "add",
                "subject": subj,
                "field": "evidence_note",
                "value": f"cited-{i:03d}",
                "evidence": ev.model_dump(mode="json"),
            }
        )
        # Non-workspace self-source commitment (distinct exact_bytes Capture).
        changes.append(
            {
                "op": "set",
                "subject": subj,
                "field": "ruling",
                "value": f"non-workspace-ruling-{name}-{i:03d}",
            }
        )
        if i < retired_count:
            ret_ev = observe_evidence(
                FileEvidence(file=f"{_rel_path(i)}#hist-sel-{i:03d}"),
                workspace=workspace,
            )
            assert ret_ev is not None
            changes.append(
                {
                    "op": "add",
                    "subject": subj,
                    "field": "evidence_note",
                    "value": f"retired-{i:03d}",
                    "evidence": ret_ev.model_dump(mode="json"),
                }
            )

    outcome = playbill_api.playbill_write(
        instance_id,
        request=WriteRequest.model_validate(
            {"because": f"seed {name} multi-file citations", "changes": changes}
        ),
    )
    assert outcome.status == "accepted", outcome.refusal

    sample_claim = ""
    sample_cited_claim = ""
    retired_claims: list[str] = []
    for req_change, change in zip(changes, outcome.changes, strict=True):
        if change.claim is None:
            continue
        if change.subject == f"{KIND}/item-000" and change.field == "title":
            sample_claim = change.claim
        val = req_change.get("value")
        if change.subject == f"{KIND}/item-000" and change.field == "evidence_note":
            if isinstance(val, str) and not val.startswith("retired-"):
                sample_cited_claim = change.claim
        if change.field == "evidence_note" and isinstance(val, str) and val.startswith("retired-"):
            retired_claims.append(change.claim)
    assert sample_claim
    assert sample_cited_claim
    assert len(retired_claims) == retired_count

    if retired_claims:
        retire_outcome = playbill_api.playbill_write(
            instance_id,
            request=WriteRequest.model_validate(
                {
                    "because": f"retire {retired_count} workspace selection citations",
                    "changes": [{"op": "retire", "target": cid} for cid in retired_claims],
                }
            ),
        )
        assert retire_outcome.status == "accepted", retire_outcome.refusal

    # Catch up every `next` consumer part to steady state with current UTC time so
    # Tier 1 reads serve from maintained indexes rather than cold in-memory derivation.
    from cruxible_core.consumers.next import (
        evidence as evidence_consumer,
    )
    from cruxible_core.consumers.next import (
        facts as facts_consumer,
    )
    from cruxible_core.consumers.next import (
        line_inputs as line_inputs_consumer,
    )
    from cruxible_core.consumers.next import (
        line_upgrades as line_upgrades_consumer,
    )
    from cruxible_core.consumers.next import (
        predictions as predictions_consumer,
    )
    from cruxible_core.consumers.next import (
        settled_refusals as settled_refusals_consumer,
    )

    manager = get_playbill_manager()
    managed = manager.get(instance_id)
    now = datetime.now(UTC)
    daemon_id = manager.consumer_runner.daemon_id
    for mod in (
        evidence_consumer,
        facts_consumer,
        predictions_consumer,
        settled_refusals_consumer,
        line_upgrades_consumer,
        line_inputs_consumer,
    ):
        part = mod._PART  # noqa: SLF001
        part.match(managed, now=now, daemon_id=daemon_id)
        for unit in tuple(part.due(managed, now=now)):
            part.run(manager, instance_id, unit, now=now)
    settle_advertisement(managed)

    bindings = bindings_from_mapping(WorkspaceFiles(workspace).coverage_bindings())
    all_obs = observe_workspace(bindings, root=workspace, files=rel_paths)
    single_obs = observe_workspace(bindings, root=workspace, files=(rel_paths[0],))
    assert len(all_obs) == file_count
    assert len(single_obs) == 1

    return MultiFileWorld(
        name=name,
        file_count=file_count,
        non_workspace_count=file_count,
        retired_count=retired_count,
        instance_id=instance_id,
        workspace=workspace,
        source_ids=source_ids,
        rel_paths=rel_paths,
        sample_subject=f"{KIND}/item-000",
        sample_claim=sample_claim,
        sample_cited_claim=sample_cited_claim,
        sample_source_id=source_ids[0],
        all_observations=all_obs,
        single_observation=single_obs,
    )


@pytest.fixture(scope="module")
def mf_session(tmp_path_factory: pytest.TempPathFactory) -> Iterator[MultiFileSession]:
    base_dir = tmp_path_factory.mktemp("next-workspace-scale")
    state_root = base_dir / "state"
    work_dir = base_dir / "workspaces"
    state_root.mkdir()
    work_dir.mkdir()
    old_env = {
        key: None
        for key in (
            "CRUXIBLE_STATE_ROOT",
            "CRUXIBLE_SERVER_AUTH",
            "CRUXIBLE_SERVER_TOKEN",
            "CRUXIBLE_RUNTIME_BOOTSTRAP_SECRET",
        )
    }
    import os

    for key in list(old_env):
        old_env[key] = os.environ.get(key)
    os.environ["CRUXIBLE_STATE_ROOT"] = str(state_root)
    for key in (
        "CRUXIBLE_SERVER_AUTH",
        "CRUXIBLE_SERVER_TOKEN",
        "CRUXIBLE_RUNTIME_BOOTSTRAP_SECRET",
    ):
        os.environ.pop(key, None)

    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()
    try:
        with trace_sqlite(state_root):
            small = _build_world(work_dir, name="small", file_count=F_SMALL)
            large = _build_world(work_dir, name="large", file_count=F_LARGE)
            yield MultiFileSession(state_root=state_root, small=small, large=large)
    finally:
        get_playbill_manager().consumer_runner.close()
        get_playbill_manager().clear()
        reset_registry()
        reset_runtime_credential_store()
        reset_permissions()
        for key, prior in old_env.items():
            if prior is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prior


def _total_proofs(coverage_result: Any) -> int:
    spans = coverage_result.result["spans"]
    return sum(len(span["commitment_scan_proofs"]) for span in spans)


def _http_payloads(world: MultiFileWorld) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    for sid, rel in zip(world.source_ids, world.rel_paths, strict=True):
        content = (world.workspace / rel).read_bytes()
        payloads.append(
            {
                "tag": "playbill-coverage-working-source-observation-v1",
                "source": {
                    "tag": "playbill-logical-source-identity-v1",
                    "plane": "external",
                    "identity": sid,
                },
                "content_base64": base64.b64encode(content).decode("ascii"),
                "content_digest": "sha256:" + hashlib.sha256(content).hexdigest(),
                "byte_length": len(content),
                "selections": [],
            }
        )
    return payloads


def _build_synthetic_coverage(file_count: int, wanted_count: int) -> tuple[Any, Any, Any, Any]:
    sources = [
        LogicalSourceIdentity(plane="external", identity=f"synth-{i:03d}")
        for i in range(file_count)
    ]
    caps = []
    files = []
    for i, src in enumerate(sources):
        body = f"hdr-{i:03d}\nselection-token-{i:03d}-bytes\nftr-{i:03d}\n".encode()
        files.append(cov_working(src, body))
        if i % 2 == 0:
            caps.append(cov_capture(src, body, name=f"whole-{i:03d}"))
        else:
            caps.append(
                cov_capture(src, f"selection-token-{i:03d}-bytes".encode(), name=f"sel-{i:03d}")
            )
    extra = 0
    while len(caps) < wanted_count:
        foreign = LogicalSourceIdentity(plane="external", identity=f"nonws-{extra:04d}")
        caps.append(
            cov_capture(
                foreign, f"nonws-commitment-{extra:04d}-marker".encode(), name=f"nw-{extra:04d}"
            )
        )
        extra += 1
    citations = cov_index_v2(*caps)
    snap = cov_overlay(*files, citations=citations)
    manifest = cov_manifest_v2(citations, snap)
    req = cov_request(*sources)
    return citations, snap, manifest, req


# -- 1. Pure-Python resolve_coverage_v3 scaling & O(F^2*W^2) regression proof ----------


@pytest.mark.parametrize("precompute_digests", [True, False], ids=["precomputed", "default"])
def test_resolve_coverage_v3_fixed_wanted_scales_linearly_in_files(
    precompute_digests: bool,
) -> None:
    wanted_count = 80
    c_small, s_small, m_small, r_small = _build_synthetic_coverage(F_SMALL, wanted_count)
    c_large, s_large, m_large, r_large = _build_synthetic_coverage(F_LARGE, wanted_count)

    def _run(c: Any, s: Any, m: Any, r: Any) -> int:
        from cruxible_core.coverage.resolver import _resolve_coverage_v3_with_digests

        if precompute_digests:
            idx_digest = evidence_citation_index_digest(c)
            ovl_digest = working_occurrence_overlay_digest(s)

            def _call() -> Any:
                return _resolve_coverage_v3_with_digests(
                    r,
                    index=c,
                    overlay=s,
                    access=cov_profile(),
                    manifest=m,
                    index_digest=idx_digest,
                    overlay_digest=ovl_digest,
                )
        else:

            def _call() -> Any:
                return resolve_coverage_v3(r, index=c, overlay=s, access=cov_profile(), manifest=m)

        # Warm lazy PrivateAttr caches once, then measure twice for determinism.
        _call()
        with measure_python_calls() as first:
            res1 = _call()
        with measure_python_calls() as second:
            res2 = _call()
        assert res1.summary.returned_spans == len(r.spans)
        assert res1.overlay_digest == res2.overlay_digest
        assert first.calls == second.calls, (first, second)
        return first.calls

    small_calls = _run(c_small, s_small, m_small, r_small)
    large_calls = _run(c_large, s_large, m_large, r_large)
    ratio = large_calls / small_calls
    assert ratio <= LINEAR_CALL_MULTIPLIER, (
        f"resolve_coverage_v3 python_calls grew super-linearly for {SCALE_FACTOR}x files "
        f"(fixed W={wanted_count}): small={small_calls}, large={large_calls}, ratio={ratio:.2f}x "
        f"(max {LINEAR_CALL_MULTIPLIER:.2f}x)"
    )


def test_python_calls_guard_rejects_unindexed_linear_scanned_regression() -> None:
    """Prove the counter separates O(1) indexed scan checks from pre-fix O(F^2*W^2) scans."""

    wanted_count = 40
    f_lo, f_hi = 4, 16  # 4x files -> 4x linear vs 16x quadratic
    _, s_lo, _, r_lo = _build_synthetic_coverage(f_lo, wanted_count)
    _, s_hi, _, r_hi = _build_synthetic_coverage(f_hi, wanted_count)

    def _pairs(snap: Any) -> tuple[tuple[str, int], ...]:
        return tuple(
            sorted({(p.commitment_digest, p.byte_length) for p in snap.source_scan_proofs})
        )

    def _indexed(snap: Any, req: Any) -> int:
        pairs = _pairs(snap)
        snap.scanned_for(req.spans[0].source)
        with measure_python_calls() as sample:
            for span in req.spans:
                for digest, length in pairs:
                    assert snap.scanned(span.source, digest, length)
        return sample.calls

    def _legacy_linear(snap: Any, req: Any) -> int:
        pairs = _pairs(snap)
        with measure_python_calls() as sample:
            for span in req.spans:
                for digest, length in pairs:
                    key = (span.source.sort_key, digest.encode("ascii"), length)
                    assert any(item.sort_key == key for item in snap.source_scan_proofs)
        return sample.calls

    indexed_ratio = _indexed(s_hi, r_hi) / _indexed(s_lo, r_lo)
    legacy_ratio = _legacy_linear(s_hi, r_hi) / _legacy_linear(s_lo, r_lo)
    assert indexed_ratio <= (f_hi / f_lo) * 1.5, indexed_ratio
    assert legacy_ratio > (f_hi / f_lo) * 3.0, legacy_ratio


# -- 2. Served playbill_resolve_coverage (single-file & multi-file) --------------------


def test_coverage_resolve_scoped_single_file_is_flat(mf_session: MultiFileSession) -> None:
    measured: dict[str, dict[str, int]] = {}
    for world in (mf_session.small, mf_session.large):
        # Warm once so memoized envelope/scanner entries match across both sizes.
        playbill_api.playbill_resolve_coverage(
            world.instance_id,
            observations=world.single_observation,
            only_observed_sources=True,
        )
        settle_advertisement(world.instance)
        with counting(world.root, count_python_calls=True) as window:
            res = playbill_api.playbill_resolve_coverage(
                world.instance_id,
                observations=world.single_observation,
                only_observed_sources=True,
            )
        record_payload_bytes(window, world.single_observation, res)
        assert not window.unexplained, window.unexplained[:5]
        assert len(res.result["spans"]) == 1
        measured[world.name] = dict(window.counts)

    bounds = {
        "python_calls": PYTHON_CALLS_SLACK,
        "payload_bytes": PAYLOAD_BYTES_SLACK,
        "sql_statements": SLACK["sql_statements"],
        "sql_vm_steps": SLACK["sql_vm_steps"],
        "file_opens": SLACK["file_opens"],
        "cas_body_reads": SLACK["cas_body_reads"],
    }
    for name, slack in bounds.items():
        small_v, large_v = measured["small"][name], measured["large"][name]
        allowed = small_v * RATIO + slack
        assert large_v <= allowed, (
            f"coverage.resolve(scoped, 1 file) {name}: small={small_v}, large={large_v}, "
            f"allowed={allowed:g}"
        )


@pytest.mark.parametrize("counter", ["sql_statements", "sql_vm_steps", "python_calls"])
def test_coverage_resolve_unscoped_single_file_flat_bound(
    mf_session: MultiFileSession, counter: str
) -> None:
    """Default served coverage resolve is O(observed) (only_observed_sources=True)."""
    measured: dict[str, int] = {}
    for world in (mf_session.small, mf_session.large):
        playbill_api.playbill_resolve_coverage(
            world.instance_id,
            observations=world.single_observation,
        )
        settle_advertisement(world.instance)
        with counting(world.root, count_python_calls=True) as window:
            playbill_api.playbill_resolve_coverage(
                world.instance_id,
                observations=world.single_observation,
            )
        assert not window.unexplained, window.unexplained[:5]
        measured[world.name] = window.counts[counter]

    slack = PYTHON_CALLS_SLACK if counter == "python_calls" else SLACK[counter]
    assert measured["large"] <= measured["small"] * RATIO + slack, (counter, measured)


@pytest.mark.parametrize("only_observed_sources", [True, False], ids=["scoped", "unscoped"])
def test_coverage_resolve_all_files_python_calls_per_proof_is_constant(
    mf_session: MultiFileSession, only_observed_sources: bool
) -> None:
    stats: dict[str, tuple[int, int]] = {}
    for world in (mf_session.small, mf_session.large):
        playbill_api.playbill_resolve_coverage(
            world.instance_id,
            observations=world.all_observations,
            only_observed_sources=only_observed_sources,
        )
        settle_advertisement(world.instance)
        with counting(world.root, count_python_calls=True) as window:
            res = playbill_api.playbill_resolve_coverage(
                world.instance_id,
                observations=world.all_observations,
                only_observed_sources=only_observed_sources,
            )
        assert not window.unexplained, window.unexplained[:5]
        assert len(res.result["spans"]) == world.file_count
        proofs = _total_proofs(res)
        assert proofs >= world.file_count * world.file_count, (world.name, proofs)
        stats[world.name] = (window.counts["python_calls"], proofs)

    small_calls, small_proofs = stats["small"]
    large_calls, large_proofs = stats["large"]
    small_per_proof = small_calls / small_proofs
    large_per_proof = large_calls / large_proofs
    assert large_per_proof <= small_per_proof * PER_PROOF_RATIO, (
        f"only_observed_sources={only_observed_sources}: per-proof python_calls grew "
        f"(small={small_calls}/{small_proofs}={small_per_proof:.2f}, "
        f"large={large_calls}/{large_proofs}={large_per_proof:.2f}, "
        f"ratio={large_per_proof / small_per_proof:.2f}x)"
    )


@pytest.mark.xfail(strict=True, reason=_OWNER_SCOPED_PROOFS)
@pytest.mark.parametrize("only_observed_sources", [False, True], ids=["unscoped", "scoped"])
def test_coverage_resolve_all_files_payload_bytes_scales_linearly(
    mf_session: MultiFileSession, only_observed_sources: bool
) -> None:
    sizes: dict[str, int] = {}
    for world in (mf_session.small, mf_session.large):
        res = playbill_api.playbill_resolve_coverage(
            world.instance_id,
            observations=world.all_observations,
            only_observed_sources=only_observed_sources,
        )
        sizes[world.name] = serialized_payload_bytes(res)
    allowed = sizes["small"] * LINEAR_PAYLOAD_MULTIPLIER + 4096
    assert sizes["large"] <= allowed, (only_observed_sources, sizes, allowed)


# -- 3. End-to-end client-observed `next` (`observe_next_workspace_with_coverage`) -----


def _observe_via_http(
    world: MultiFileWorld,
    *,
    only_source_ids: tuple[str, ...] | None = None,
    ref: str | None = None,
    allow_unchanged_shortcut: bool | None = None,
) -> tuple[dict[str, object], Any, dict[str, Any]]:
    payload_counter = HttpPayloadCounter(create_app())
    http = TestClient(payload_counter)
    client = CruxibleClient(base_url="http://testserver")
    client._client = http  # type: ignore[assignment]
    try:
        profile_json = _ACCESS.model_dump(mode="json")
        base_obs = (
            None
            if ref is not None
            else (
                observe_next_workspace(world.workspace, only_source_ids=only_source_ids)
                if only_source_ids is not None
                else observe_next_workspace(world.workspace, skip_uncited_v1_sources=True)
            )
        )
        observed, coordinate = observe_next_workspace_with_coverage(
            client,
            world.instance_id,
            world.workspace,
            observation=base_obs,
            access_profile=profile_json,
            only_source_ids=only_source_ids,
            ref=ref,
            allow_unchanged_shortcut=(
                only_source_ids is None
                if allow_unchanged_shortcut is None
                else allow_unchanged_shortcut
            ),
        )
        result = client.next(
            world.instance_id,
            ref=ref,
            evaluation_time=_now_iso(),
            access_profile=profile_json,
            at=coordinate,
            workspace_observation=observed,
        )
        return observed, result, payload_counter.snapshot()
    finally:
        http.close()


def test_end_to_end_next_workspace_observation_subquadratic_python_calls(
    mf_session: MultiFileSession,
) -> None:
    stats: dict[str, tuple[int, int]] = {}
    for world in (mf_session.small, mf_session.large):
        observed, http_result, wire = _observe_via_http(world, allow_unchanged_shortcut=False)
        source_obs = observed.get("source_observations")
        assert isinstance(source_obs, list) and len(source_obs) == world.file_count
        assert http_result.coordinate is not None
        assert wire["total_bytes"] > 0
        proof_count = sum(len(item.get("commitment_scan_proofs", ())) for item in source_obs)
        assert proof_count >= world.file_count * world.file_count

        # Measure in-process playbill_next validation + fold with the populated F-file observation.
        req_payload = NextRequest(
            evaluation_time=_now_iso(),
            access_profile=_ACCESS,
            workspace_observation=NextWorkspaceObservation.model_validate(observed),
        )
        playbill_api.playbill_next(world.instance_id, request=req_payload)
        settle_advertisement(world.instance)
        with counting(world.root, count_python_calls=True) as window:
            res = playbill_api.playbill_next(world.instance_id, request=req_payload)
        assert not window.unexplained, window.unexplained[:5]
        assert res.coordinate is not None
        stats[world.name] = (window.counts["python_calls"], proof_count)

    small_calls, small_proofs = stats["small"]
    large_calls, large_proofs = stats["large"]
    assert (large_calls / large_proofs) <= (small_calls / small_proofs) * PER_PROOF_RATIO, stats


def test_end_to_end_next_wire_payload_bytes_scales_linearly(
    mf_session: MultiFileSession,
) -> None:
    """Default unchanged-shortcut full next avoids /coverage/resolve and scales linearly."""
    wire_bytes: dict[str, int] = {}
    py_calls: dict[str, int] = {}
    for world in (mf_session.small, mf_session.large):
        observed, _res, wire = _observe_via_http(world)
        source_obs = observed.get("source_observations")
        assert isinstance(source_obs, list) and len(source_obs) == world.file_count
        assert all(item.get("unchanged") is True for item in source_obs)
        cov_path = f"/api/v1/{world.instance_id}/coverage/resolve"
        assert int(wire["requests_by_path"].get(cov_path, 0)) == 0, (world.name, wire)
        wire_bytes[world.name] = int(wire["total_bytes"])

        req_payload = NextRequest(
            evaluation_time=_now_iso(),
            access_profile=_ACCESS,
            workspace_observation=NextWorkspaceObservation.model_validate(observed),
        )
        playbill_api.playbill_next(world.instance_id, request=req_payload)
        settle_advertisement(world.instance)
        with counting(world.root, count_python_calls=True) as window:
            res = playbill_api.playbill_next(world.instance_id, request=req_payload)
        assert not window.unexplained, window.unexplained[:5]
        assert res.coordinate is not None
        py_calls[world.name] = window.counts["python_calls"]

    allowed_wire = wire_bytes["small"] * LINEAR_PAYLOAD_MULTIPLIER + 8192
    assert wire_bytes["large"] <= allowed_wire, (wire_bytes, allowed_wire)
    allowed_calls = py_calls["small"] * LINEAR_PAYLOAD_MULTIPLIER + PYTHON_CALLS_SLACK
    assert py_calls["large"] <= allowed_calls, (py_calls, allowed_calls)


def test_end_to_end_next_unchanged_shortcut_single_changed_file_coverage_is_flat(
    mf_session: MultiFileSession,
) -> None:
    """With 1 file changed out of F, /coverage/resolve gets only that 1 file across 10x scale."""
    cov_req_bytes: dict[str, int] = {}
    total_wire_bytes: dict[str, int] = {}
    for world in (mf_session.small, mf_session.large):
        target_path = world.workspace / world.rel_paths[0]
        original = target_path.read_text(encoding="utf-8")
        try:
            target_path.write_text(original + "\n# minor edit\n", encoding="utf-8")
            observed, _res, wire = _observe_via_http(world)
        finally:
            target_path.write_text(original, encoding="utf-8")
        source_obs = observed.get("source_observations")
        assert isinstance(source_obs, list) and len(source_obs) == world.file_count
        unchanged_count = sum(1 for item in source_obs if item.get("unchanged") is True)
        assert unchanged_count == world.file_count - 1, (world.name, unchanged_count)
        cov_path = f"/api/v1/{world.instance_id}/coverage/resolve"
        cov_req_bytes[world.name] = int(wire["requests_by_path"].get(cov_path, 0))
        assert cov_req_bytes[world.name] > 0
        total_wire_bytes[world.name] = int(wire["total_bytes"])

    # Only 1 file's contents sent to /coverage/resolve regardless of F=6 vs F=60!
    allowed_cov = cov_req_bytes["small"] * RATIO + PAYLOAD_BYTES_SLACK
    assert cov_req_bytes["large"] <= allowed_cov, (cov_req_bytes, allowed_cov)
    allowed_wire = total_wire_bytes["small"] * LINEAR_PAYLOAD_MULTIPLIER + 8192
    assert total_wire_bytes["large"] <= allowed_wire, (total_wire_bytes, allowed_wire)


# -- 4. Tier 1 hot-loop routes: O(1) python_calls & payload_bytes ----------------------


def _tier1_call(route: str, world: MultiFileWorld) -> Any:
    if route == "orient":
        return playbill_api.playbill_orient(world.instance_id)
    if route == "get.subject":
        return playbill_api.playbill_get(
            world.instance_id, request=GetRequest(ref=world.sample_subject)
        )
    if route == "get.claim":
        return playbill_api.playbill_get(
            world.instance_id, request=GetRequest(ref=world.sample_claim)
        )
    if route == "query.where":
        res = playbill_api.playbill_query(
            world.instance_id,
            request=QueryRequest.model_validate(
                {
                    "kind": KIND,
                    "where": [{"field": "subject_id", "in": ["item-000", "item-001", "item-002"]}],
                    "select": ["status"],
                }
            ),
        )
        assert len(res.rows) == 3, (world.name, res)
        return res
    if route == "backlinks.file":
        res = playbill_api.playbill_backlinks(
            world.instance_id, request=BacklinksRequest(file=world.sample_source_id)
        )
        assert res.links, (world.name, world.sample_source_id, res)
        return res
    if route == "next.bare":
        return playbill_api.playbill_next(
            world.instance_id,
            request=NextRequest(evaluation_time=_now_iso(), access_profile=_ACCESS),
        )
    raise AssertionError(f"unknown Tier 1 route: {route}")


@pytest.mark.parametrize(
    "route",
    ["orient", "get.subject", "get.claim", "query.where", "backlinks.file", "next.bare"],
)
def test_tier1_hot_loop_routes_have_flat_python_calls_and_payload_bytes(
    mf_session: MultiFileSession, route: str
) -> None:
    measured: dict[str, dict[str, int]] = {}
    for world in (mf_session.small, mf_session.large):
        _tier1_call(route, world)
        settle_advertisement(world.instance)
        with counting(world.root, count_python_calls=True) as window:
            result = _tier1_call(route, world)
        record_payload_bytes(window, result)
        assert not window.unexplained, window.unexplained[:5]
        measured[world.name] = {
            "python_calls": window.counts["python_calls"],
            "payload_bytes": window.counts["payload_bytes"],
        }

    for counter, slack in (
        ("python_calls", PYTHON_CALLS_SLACK),
        ("payload_bytes", PAYLOAD_BYTES_SLACK),
    ):
        small_v, large_v = measured["small"][counter], measured["large"][counter]
        allowed = small_v * RATIO + slack
        assert large_v <= allowed, (
            f"tier1 {route} {counter}: small={small_v}, large={large_v}, allowed={allowed:g}"
        )


def test_tier1_query_unfiltered_page_is_flat(mf_session: MultiFileSession) -> None:
    measured: dict[str, int] = {}
    for world in (mf_session.small, mf_session.large):
        req = QueryRequest(kind=KIND, limit=5)
        playbill_api.playbill_query(world.instance_id, request=req)
        settle_advertisement(world.instance)
        with counting(world.root, count_python_calls=True) as window:
            res = playbill_api.playbill_query(world.instance_id, request=req)
        assert not window.unexplained, window.unexplained[:5]
        assert len(res.rows) == 5
        measured[world.name] = window.counts["python_calls"]
    allowed = measured["small"] * RATIO + PYTHON_CALLS_SLACK
    assert measured["large"] <= allowed, (measured, allowed)


def test_tier1_scoped_single_file_next_coverage_payload_is_flat(
    mf_session: MultiFileSession,
) -> None:
    """Scoped ``only_source_ids`` observation sends 1 file and keeps /coverage/resolve wire O(1)."""

    cov_bytes: dict[str, int] = {}
    for world in (mf_session.small, mf_session.large):
        observed, _http_res, wire = _observe_via_http(
            world, only_source_ids=(world.sample_source_id,)
        )
        source_obs = observed.get("source_observations")
        assert isinstance(source_obs, list) and len(source_obs) == 1, (world.name, source_obs)
        cov_path = f"/api/v1/{world.instance_id}/coverage/resolve"
        total_cov = int(wire["requests_by_path"].get(cov_path, 0)) + int(
            wire["responses_by_path"].get(cov_path, 0)
        )
        assert total_cov > 0, (world.name, wire)
        cov_bytes[world.name] = total_cov

    allowed = cov_bytes["small"] * RATIO + PAYLOAD_BYTES_SLACK
    assert cov_bytes["large"] <= allowed, (
        f"tier1 next.scoped_single_file /coverage/resolve wire bytes: "
        f"small={cov_bytes['small']}, large={cov_bytes['large']}, allowed={allowed:g}"
    )


def test_tier1_scoped_single_file_next_python_calls_is_flat(
    mf_session: MultiFileSession,
) -> None:
    measured: dict[str, int] = {}
    for world in (mf_session.small, mf_session.large):
        observed, _http_res, _wire = _observe_via_http(
            world, only_source_ids=(world.sample_source_id,)
        )
        assert observed.get("observed_source_ids") == [world.sample_source_id]
        req = NextRequest(
            evaluation_time=_now_iso(),
            access_profile=_ACCESS,
            limit=5,
            workspace_observation=NextWorkspaceObservation.model_validate(observed),
        )
        playbill_api.playbill_next(world.instance_id, request=req)
        settle_advertisement(world.instance)
        with counting(world.root, count_python_calls=True) as window:
            res = playbill_api.playbill_next(world.instance_id, request=req)
        assert not window.unexplained, window.unexplained[:5]
        assert res.coordinate is not None
        assert res.status.observed_source_ids == [world.sample_source_id]
        assert res.status.unobserved_sources_omitted is True
        assert not any(item.reason == "citation_source_unobserved" for item in res.items)
        measured[world.name] = window.counts["python_calls"]

    allowed = measured["small"] * RATIO + PYTHON_CALLS_SLACK
    assert measured["large"] <= allowed, (
        f"tier1 next.scoped_single_file python_calls: "
        f"small={measured['small']}, large={measured['large']}, allowed={allowed:g}"
    )


@pytest.mark.parametrize("target_kind", ["subject", "cited_claim", "uncited_claim"])
def test_narrowed_next_ref_file_scan_is_flat_across_other_cited_files(
    mf_session: MultiFileSession, target_kind: str
) -> None:
    """Narrowed ``next(ref=...)`` file scan & HTTP wire do not grow with other cited files."""

    wire_totals: dict[str, int] = {}
    cov_totals: dict[str, int] = {}
    for world in (mf_session.small, mf_session.large):
        if target_kind == "subject":
            ref = world.sample_subject
            expected_sources = [world.sample_source_id]
            expected_ref = f"Subject:{world.sample_subject}"
        elif target_kind == "cited_claim":
            ref = world.sample_cited_claim
            expected_sources = [world.sample_source_id]
            expected_ref = f"Claim:{world.sample_cited_claim}"
        else:
            ref = world.sample_claim
            expected_sources = []
            expected_ref = f"Claim:{world.sample_claim}"

        # Disable the unchanged shortcut too so even a changed target file proves
        # /coverage/resolve and /next wire bytes stay O(1) across 10x unrelated files.
        observed, http_res, wire = _observe_via_http(world, ref=ref, allow_unchanged_shortcut=False)
        source_obs = observed.get("source_observations")
        assert isinstance(source_obs, list) and len(source_obs) == len(expected_sources), (
            world.name,
            target_kind,
            source_obs,
        )
        assert observed.get("observed_source_ids") == expected_sources
        assert http_res.ref is not None and http_res.ref.startswith(expected_ref)
        assert http_res.status.unobserved_sources_omitted is False
        cov_path = f"/api/v1/{world.instance_id}/coverage/resolve"
        cov_totals[world.name] = int(wire["requests_by_path"].get(cov_path, 0)) + int(
            wire["responses_by_path"].get(cov_path, 0)
        )
        wire_totals[world.name] = int(wire["total_bytes"])

    allowed_cov = cov_totals["small"] * RATIO + PAYLOAD_BYTES_SLACK
    assert cov_totals["large"] <= allowed_cov, (
        f"next(ref={target_kind}) /coverage/resolve bytes grew with unrelated cited files: "
        f"small={cov_totals['small']}, large={cov_totals['large']}, allowed={allowed_cov:g}"
    )
    allowed_wire = wire_totals["small"] * RATIO + PAYLOAD_BYTES_SLACK
    assert wire_totals["large"] <= allowed_wire, (
        f"next(ref={target_kind}) total HTTP wire bytes grew with unrelated cited files: "
        f"small={wire_totals['small']}, large={wire_totals['large']}, allowed={allowed_wire:g}"
    )


@pytest.mark.parametrize("adverse_kind", ["remote", "snapshot"])
def test_tier1_scoped_single_file_next_is_flat_with_adverse_non_workspace_sources(
    tmp_path: Path, adverse_kind: str
) -> None:
    """One-source omission probe stays flat with 10x unrelated remote or snapshot citations."""
    from cruxible_client.contracts.snapshot_selectors import select_snapshot_observation
    from cruxible_client.contracts.sources import (
        RemoteSourceSpec,
        SnapshotSourceSpec,
        WorkspaceSourceSpec,
    )
    from cruxible_client.contracts.write import (
        SetChange,
        SnapshotEvidence,
        WriteSourceRegistration,
    )
    from cruxible_core.consumers.next import facts as next_facts
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.discovery.next import NextSourceObservation, service_playbill_next
    from tests.test_sources.test_next_source_semantics import (
        KIND as SRC_KIND,
    )
    from tests.test_sources.test_next_source_semantics import (
        _caller,
        _file_obs,
        _seed_family_admitting_world,
        _whole_file_obs,
    )

    measured: dict[str, dict[str, int]] = {}
    with trace_sqlite(tmp_path):
        for label, count in (("small", 12), ("large", 120)):
            inst_dir = tmp_path / f"{adverse_kind}_{label}"
            inst_dir.mkdir()
            instance, keys = _seed_family_admitting_world(inst_dir)
            ws_bytes = b"sole workspace source\n"
            changes: list[SetChange] = [
                SetChange(
                    subject=f"{SRC_KIND}/ws-sole",
                    field="title",
                    value="Workspace Sole",
                    evidence=_whole_file_obs("m-ws-sole", ws_bytes),
                )
            ]
            sources: list[WriteSourceRegistration] = [
                WriteSourceRegistration(
                    source_id="m-ws-sole",
                    spec=WorkspaceSourceSpec(root="default", path="docs/sole.md"),
                )
            ]
            for idx in range(count):
                # Place half lexicographically before and half after "m-ws-sole".
                prefix = "a" if idx < count // 2 else "z"
                sid = f"{prefix}-{adverse_kind}-{idx:04d}"
                body = f"# {sid}\n\nClause for {sid}.\n".encode()
                if adverse_kind == "remote":
                    sources.append(
                        WriteSourceRegistration(
                            source_id=sid,
                            spec=RemoteSourceSpec(
                                uri=f"https://docs.example.com/{sid}",
                                provider="web.fetch",
                            ),
                        )
                    )
                    changes.append(
                        SetChange(
                            subject=f"{SRC_KIND}/sub-{idx:04d}",
                            field="title",
                            value=f"Remote {idx}",
                            evidence=_file_obs(sid, body, f"Clause for {sid}."),
                        )
                    )
                else:
                    stored = instance.body_store().store(body)
                    sources.append(
                        WriteSourceRegistration(
                            source_id=sid,
                            spec=SnapshotSourceSpec(
                                body_digest=stored.digest,
                                byte_length=len(body),
                                label=f"{sid}.md",
                            ),
                        )
                    )
                    snap_obs = select_snapshot_observation(
                        body, source_id=sid, anchor=f"Clause for {sid}."
                    )
                    changes.append(
                        SetChange(
                            subject=f"{SRC_KIND}/sub-{idx:04d}",
                            field="title",
                            value=f"Snapshot {idx}",
                            evidence=SnapshotEvidence(source_id=sid, observation=snap_obs),
                        )
                    )

            outcome = service_playbill_write(
                instance,
                request=WriteRequest(
                    changes=tuple(changes),
                    sources=tuple(sources),
                    because=f"seed {count} adverse {adverse_kind} sources",
                ),
                caller=_caller(keys),
            )
            assert outcome.status == "accepted", outcome
            eval_time = datetime.now(UTC)
            next_facts.catch_up(instance, now=eval_time)

            obs = NextWorkspaceObservation(
                source_observations=(
                    NextSourceObservation(
                        source_id="m-ws-sole",
                        observed_source_digest="sha256:" + hashlib.sha256(ws_bytes).hexdigest(),
                        byte_length=len(ws_bytes),
                        marker_summaries=(),
                        occurrences=(),
                        commitment_scan_proofs=(),
                        citation_window_observations=(),
                        scan_notes=(),
                        marker_notes=(),
                    ),
                ),
                observed_roots=("default",),
                observed_source_ids=("m-ws-sole",),
            )
            req = NextRequest(
                evaluation_time=eval_time,
                access_profile=_ACCESS,
                limit=5,
                workspace_observation=obs,
            )
            # Warm caches once, then count deterministic SQL statements, VM steps, and Python calls.
            warm = service_playbill_next(instance, request=req)
            assert warm.items == (), warm.items
            assert warm.status.observed_source_ids == ("m-ws-sole",)
            assert warm.status.unobserved_sources_omitted is False
            settle_advertisement(instance)
            with counting(inst_dir, count_python_calls=True) as window:
                res = service_playbill_next(instance, request=req)
            assert not window.unexplained, window.unexplained[:5]
            assert res.items == (), res.items
            assert res.status.observed_source_ids == ("m-ws-sole",)
            assert res.status.unobserved_sources_omitted is False
            measured[label] = {
                "sql_statements": window.counts["sql_statements"],
                "sql_vm_steps": window.counts["sql_vm_steps"],
                "python_calls": window.counts["python_calls"],
            }

    for counter, slack in (
        ("sql_statements", 4),
        ("sql_vm_steps", 256),
        ("python_calls", PYTHON_CALLS_SLACK),
    ):
        small_v, large_v = measured["small"][counter], measured["large"][counter]
        allowed = small_v * RATIO + slack
        assert large_v <= allowed, (
            f"adverse {adverse_kind} scoped next {counter}: "
            f"small={small_v}, large={large_v}, allowed={allowed:g}"
        )


# -- 5. Tier 3 daemon health: concurrent cheap-read isolation --------------------------


def _wait_for_unix_socket(sock_path: Path, *, timeout_s: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if sock_path.exists():
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                    probe.settimeout(0.2)
                    probe.connect(str(sock_path))
                return
            except OSError:
                pass
        time.sleep(0.02)
    raise AssertionError(f"uvicorn unix socket did not accept connections at {sock_path}")


def test_concurrent_cheap_reads_are_not_starved_during_multifile_coverage_resolve(
    mf_session: MultiFileSession,
) -> None:
    """Cheap reads (/version, /orient, /get) stay responsive during 60-file coverage/resolve."""

    world = mf_session.large
    obs_payload = _http_payloads(world)
    assert len(obs_payload) == F_LARGE

    # Short temp dir path to stay well under macOS's 104-byte AF_UNIX limit.
    sock_dir = Path(tempfile.mkdtemp(prefix="cxsc-"))
    sock_path = sock_dir / "d.sock"
    app = create_app()
    config = uvicorn.Config(
        app,
        uds=str(sock_path),
        access_log=False,
        log_level="error",
        lifespan="off",
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    try:
        _wait_for_unix_socket(sock_path)
        heavy_started = threading.Event()
        readers_done = threading.Event()
        heavy_spans: list[int] = []
        read_latencies: dict[str, list[float]] = {"version": [], "orient": [], "get": []}

        def _make_http() -> httpx.Client:
            return httpx.Client(
                transport=httpx.HTTPTransport(uds=str(sock_path)),
                base_url="http://daemon",
                timeout=30.0,
            )

        def _heavy_worker() -> None:
            with _make_http() as http:
                body = {"observations": obs_payload, "only_observed_sources": False}
                heavy_started.set()
                # Run at least twice and keep running until readers complete all probes.
                iterations = 0
                while iterations < 2 or not readers_done.is_set():
                    resp = http.post(
                        f"/api/v1/{world.instance_id}/coverage/resolve",
                        json=body,
                    )
                    assert resp.status_code == 200, resp.text
                    heavy_spans.append(len(resp.json()["result"]["spans"]))
                    iterations += 1
                    if iterations >= 20:
                        break

        def _reader(kind: str) -> None:
            assert heavy_started.wait(timeout=10.0)
            with _make_http() as http:
                for _ in range(5):
                    t0 = time.perf_counter()
                    if kind == "version":
                        resp = http.get("/version")
                    elif kind == "orient":
                        resp = http.get(f"/api/v1/{world.instance_id}/orient")
                    else:
                        resp = http.post(
                            f"/api/v1/{world.instance_id}/get",
                            json={"ref": world.sample_subject},
                        )
                    dt = time.perf_counter() - t0
                    assert resp.status_code == 200, (kind, resp.status_code, resp.text)
                    read_latencies[kind].append(dt)

        with ThreadPoolExecutor(max_workers=4) as pool:
            heavy_fut = pool.submit(_heavy_worker)
            reader_futs = [pool.submit(_reader, kind) for kind in ("version", "orient", "get")]
            for fut in reader_futs:
                fut.result()
            readers_done.set()
            heavy_fut.result()

        assert heavy_spans and all(count == F_LARGE for count in heavy_spans), heavy_spans
        for kind, samples in read_latencies.items():
            assert len(samples) == 5, (kind, samples)
            worst = max(samples)
            assert worst < CONCURRENT_CHEAP_READ_CEILING_S, (
                f"concurrent {kind} read starved during {F_LARGE}-file coverage/resolve: "
                f"worst={worst:.3f}s (samples={[round(s, 3) for s in samples]}, "
                f"ceiling={CONCURRENT_CHEAP_READ_CEILING_S}s)"
            )
    finally:
        server.should_exit = True
        server_thread.join(timeout=10.0)
        shutil.rmtree(sock_dir, ignore_errors=True)
