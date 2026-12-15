"""Bounded changeset bytes and per-change work across history depth.

Extends ``dev.law/per-change-cost-invariant-at-scale`` to hold both work
(Git blob reads, CAS body reads, projection binds, Claim parses, canonical
encodes/digests, SQL statements/VM steps, MVCC scans) and serialized ledger
bytes (changeset receipt, proof refs, law evidence, commit delta) constant as
a Claim's evidence history grows ten-fold (``SMALL_ROUNDS = 4`` vs
``LARGE_ROUNDS = 40``).

Three two-size scenarios mirror the workloads that exposed O(N) changeset and
work growth:

- ``mixed_update``: one batch updating two unchanged Claims (one under
  ``revision_evidence="accumulate"`` and one under ``"replace"``) with fresh
  evidence alongside one value-changing Claim under ``"replace"``. Unchanged
  Claims emit governed ``ClaimEvidenceAttachment`` records instead of rewriting
  ``claims/<id>.json`` (``claim_unchanged_value_rewrites == 0``), and
  ``playbill-changeset-v4`` deduplicates dependency proof edges
  (``duplicate_proof_serialization_bytes == 0``, ``proof_edge_duplication_ratio == 1.0``).
- ``single_value_revision``: revising a single Claim under ``"replace"`` with
  fresh evidence; holds ``git_blob_reads`` and changeset bytes bounded as the
  number of historical generations and CaptureContracts grows.
- ``shared_contract_batch``: writing 12 Claims sharing one CaptureContract in
  one batch; verifies cross-member proof deduplication and bounded per-change
  work and bytes.

Additionally verifies:
- Every distinct same-value evidence relationship is preserved and readable via
  ``get(..., detail="evidence")``, SQL ``citation_uses``, and verified CAS
  envelopes/bodies; exact duplicate restatement stays an idempotent no-op;
  ``replace`` ``A -> B -> A`` never resurrects superseded attachments;
  ``accumulate`` ``A -> B`` keeps every prior capture; rebind on both
  attachment (R1) and inline citations (R2) stays coherent.
- Frozen ``playbill-changeset-v3`` verifier round-trip, tamper refusal, and
  mixed v3 + v4 + ``ClaimEvidenceAttachment`` cold genesis-to-HEAD replay.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.authoring.write_evidence import observe_evidence
from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.captures import BodyAccessContext, parse_capture_envelope
from cruxible_client.contracts.claim_types import (
    ClaimType,
    claim_type_digest,
    claim_type_path,
    render_claim_type,
)
from cruxible_client.contracts.claims import (
    ClaimArtifact,
    claim_path,
    claim_statement_digest,
    parse_claim,
)
from cruxible_client.contracts.documents import (
    DocumentAuthority,
    DocumentLifecycle,
    DocumentShell,
    render_document,
)
from cruxible_client.contracts.errors import SettlementIntegrityError
from cruxible_client.contracts.get_reads import GetRequest
from cruxible_client.contracts.proposal_models import AuthenticatedActor
from cruxible_client.contracts.write import FileEvidence, WriteOutcome, WriteRequest
from cruxible_core.governance.keys import generate_client_principal_key
from cruxible_core.indexes import mvcc as projection_mvcc
from cruxible_core.indexes import typed_sqlite as projection_typed_sqlite
from cruxible_core.ledger.checkpoints import checkpoint_path
from cruxible_core.proposals.proposals import evaluate_proposal_tree
from cruxible_core.proposals.settlement import (
    ChangeActorBinding,
    build_change_set_record,
    parse_change_set_record,
    render_change_set,
)
from cruxible_core.runtime import playbill_api
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.permissions import reset_permissions
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.credentials import reset_runtime_credential_store
from cruxible_core.server.registry import get_registry, reset_registry
from cruxible_core.service.authoring.write_verbs import WriteCaller, service_playbill_write
from cruxible_core.service.discovery.get import service_playbill_get
from cruxible_core.service.evidence.attachments import claim_with_active_attachments
from tests.core_support._support import initialize_local
from tests.core_support._write_support import (
    _REPORTS_CATALOG,
    KIND,
    OWNER,
    seed_write_vocabulary,
)
from tests.test_scale import _counters
from tests.test_scale._counters import COUNTERS, Window, counting, trace_sqlite
from tests.test_scale.test_per_change_cost import SLACK

SMALL_ROUNDS, LARGE_ROUNDS = (
    tuple(int(size) for size in os.environ["CRUXIBLE_CHANGESET_GROWTH_ROUNDS"].split(","))
    if os.environ.get("CRUXIBLE_CHANGESET_GROWTH_ROUNDS")
    else (4, 40)
)
SHARED_BATCH_CLAIMS = 12
_DESCRIPTOR_ALIASES = ("/dev/fd", "/proc/self/fd")
_ACCESS = BodyAccessContext(principal_id="owner", can_read_body=True)
_WORK_COUNTERS = tuple(name for name in COUNTERS if name not in {"git_spawns", "other_spawns"})
_WORK_RATIO = 1.5
_BYTE_RATIO = 1.25
_BYTE_SLACK = 64
_BYTE_METRICS = (
    "changeset_bytes",
    "changeset_members_bytes",
    "changeset_member_proof_refs_bytes",
    "changeset_law_evidence_bytes",
    "changeset_law_evidence_proof_refs_bytes",
    "changeset_law_evidence_result_bytes",
    "commit_delta_claim_bytes",
    "commit_delta_total_bytes",
)
_SCENARIOS = ("mixed_update", "single_value_revision", "shared_contract_batch")
WI1 = f"{KIND}/wi-1"
WI2 = f"{KIND}/wi-2"
_OPERATOR_ACTOR = AuthenticatedActor(actor_id="operator")


@dataclass
class _WorldState:
    rounds: int
    instance_id: str
    instance: PlaybillInstance
    workspace: Path
    caller: WriteCaller
    accum_claim_id: str
    replace_claim_id: str
    changing_claim_id: str


@dataclass
class _ScenarioSample:
    work: dict[str, int]
    mvcc_full_table_scans: int
    metrics: dict[str, Any]


@dataclass
class _Session:
    small: _WorldState
    large: _WorldState
    samples: dict[str, dict[str, _ScenarioSample]] = field(default_factory=dict)


def _file_ev(workspace: Path, line_text: str) -> dict[str, Any]:
    (workspace / "reports.md").write_text(f"# Reports\n\n{line_text}\n", encoding="utf-8")
    observed = observe_evidence(FileEvidence.parse(f"reports.md#{line_text}"), workspace=workspace)
    assert observed is not None
    return observed.model_dump(mode="json")


def _write(
    world: _WorldState,
    changes: list[dict[str, Any]],
    *,
    because: str = "Scale-law measurement.",
    expected_status: str = "accepted",
) -> WriteOutcome:
    request = WriteRequest.model_validate(
        {
            "changes": changes,
            "because": because,
            "accept": "if_allowed",
            "surface": "sdk",
        }
    )
    outcome = service_playbill_write(world.instance, request=request, caller=world.caller)
    assert outcome.status == expected_status, outcome.model_dump(mode="json")
    return outcome


def _install_scale_claim_types(instance: PlaybillInstance, *, actor_id: str) -> None:
    """Configure accumulate and replace captured ClaimTypes over ``reports.md``."""

    head = instance.accepted_coordinate()
    tree = dict(instance.tree_at(head.git_oid))
    base_ct_path = claim_type_path(f"{KIND}.measured")
    base_ct = ClaimType.model_validate_json(tree[base_ct_path])
    title_ct = ClaimType.model_validate_json(tree[claim_type_path(f"{KIND}.title")])

    for name, rev_mode in (("accum_metric", "accumulate"), ("replace_metric", "replace")):
        ct = title_ct.model_copy(
            update={
                "identity": title_ct.identity.model_copy(update={"name": f"{KIND}.{name}"}),
                "predicate": f"{KIND}.{name}",
                "revision_evidence": rev_mode,
                "evidence_requirement": "captured",
                "evidence_admission_policy": base_ct.evidence_admission_policy,
            }
        )
        tree[claim_type_path(f"{KIND}.{name}")] = render_claim_type(ct)

    # Also switch ``measured`` to replace + captured so single-value revision tests it directly.
    measured_prev = base_ct
    measured_next = measured_prev.model_copy(
        update={
            "revision_evidence": "replace",
            "evidence_requirement": "captured",
            "lifecycle": measured_prev.lifecycle.model_copy(
                update={"predecessor_digest": claim_type_digest(measured_prev).tagged}
            ),
        }
    )
    tree[base_ct_path] = render_claim_type(measured_next)

    evaluated = evaluate_proposal_tree(
        base_tree=instance.tree_at(head.git_oid),
        current_tree=instance.tree_at(head.git_oid),
        proposed_tree=tree,
        current=head,
        bodies=instance.body_store(),
        timestamp="2026-12-03T12:00:00.000000Z",
        rebased=False,
        actor_id=actor_id,
    )
    assert evaluated.candidate is not None and not evaluated.diagnostics, evaluated.diagnostics
    settled = instance.settle_and_activate(
        base=head,
        candidate_tree=evaluated.tree,
        candidate=evaluated.candidate,
        approvals=(),
        actor_binding=ChangeActorBinding(actor_id=actor_id),
        proposal_actor_id=actor_id,
    )
    assert settled.status == "accepted", settled


def _build_world(directory: Path, *, label: str, rounds: int) -> _WorldState:
    instance_id = f"inst_changeset_{label}"
    registered = get_registry().create_governed_instance_with_id(instance_id)
    owner = generate_client_principal_key(
        directory / "operator-custody",
        principal_id="operator",
        kind="ordinary",
        forbidden_roots=(Path(registered.record.location),),
    )
    playbill_api.playbill_init(instance_id, principals=(owner.principal,))
    instance = get_playbill_manager().get(instance_id)
    seed_write_vocabulary(instance, actor_id="operator")
    _install_scale_claim_types(instance, actor_id="operator")

    workspace = directory / "workspace"
    (workspace / ".cruxible").mkdir(parents=True, exist_ok=True)
    (workspace / ".cruxible" / "files.yaml").write_text(_REPORTS_CATALOG, encoding="utf-8")
    caller = WriteCaller(actor=_OPERATOR_ACTOR, may_approve=True, may_activate=True)

    world = _WorldState(
        rounds=rounds,
        instance_id=instance_id,
        instance=instance,
        workspace=workspace,
        caller=caller,
        accum_claim_id="",
        replace_claim_id="",
        changing_claim_id="",
    )

    # Initial seed round (round 0): establish the three tracked Claims and the 12 batch subjects.
    ev0 = _file_ev(workspace, "round 0 baseline observation")
    init_changes: list[dict[str, Any]] = [
        {"op": "set", "subject": WI1, "field": "accum_metric", "value": "steady", "evidence": ev0},
        {
            "op": "set",
            "subject": WI1,
            "field": "replace_metric",
            "value": "steady",
            "evidence": ev0,
        },
        {"op": "set", "subject": WI2, "field": "measured", "value": 0, "evidence": ev0},
    ]
    for idx in range(SHARED_BATCH_CLAIMS):
        init_changes.append(
            {
                "op": "set",
                "subject": f"{KIND}/batch-{idx:02d}",
                "field": "replace_metric",
                "value": "init",
                "evidence": ev0,
            }
        )
    seeded = _write(world, init_changes, because="Initial baseline.")
    assert seeded.changes[0].claim is not None
    assert seeded.changes[1].claim is not None
    assert seeded.changes[2].claim is not None
    world.accum_claim_id = seeded.changes[0].claim
    world.replace_claim_id = seeded.changes[1].claim
    world.changing_claim_id = seeded.changes[2].claim

    # Warm up history with `rounds` mixed rounds of fresh evidence.
    for step in range(1, rounds + 1):
        ev = _file_ev(workspace, f"round {step} fresh observation payload")
        _write(
            world,
            [
                {
                    "op": "set",
                    "subject": WI1,
                    "field": "accum_metric",
                    "value": "steady",
                    "evidence": ev,
                },
                {
                    "op": "set",
                    "subject": WI1,
                    "field": "replace_metric",
                    "value": "steady",
                    "evidence": ev,
                },
                {
                    "op": "set",
                    "subject": WI2,
                    "field": "measured",
                    "value": step,
                    "evidence": ev,
                },
            ],
            because=f"Warmup round {step}.",
        )
    return world


def _proof_ref_key(entry: dict[str, Any]) -> tuple[Any, ...]:
    return (
        entry["source_path"],
        entry["source_artifact_digest"],
        entry["target_path"],
        entry["target_artifact_digest"],
        entry["pin_role"],
    )


def _measure_generation_bytes(
    instance: PlaybillInstance, *, parent_oid: str, head_oid: str
) -> dict[str, Any]:
    """Measure exact changeset, proof-duplication, and commit-delta bytes for one generation."""

    changed_paths = instance._ledger.changed_tree_paths(parent_oid, head_oid)
    changeset_paths = [p for p in changed_paths if p.startswith("changesets/")]
    assert len(changeset_paths) == 1, f"expected one changeset receipt, got {changeset_paths}"
    cs_path = changeset_paths[0]
    cs_raw = instance.blob_at(head_oid, cs_path)
    assert cs_raw is not None
    cs_obj = json.loads(cs_raw)

    members = cs_obj.get("members", [])
    law_evidence = cs_obj.get("law_evidence", [])
    closure_proof = cs_obj.get("closure_proof", {})

    member_proof_refs = [m.get("dependency_proof_refs", []) for m in members]
    law_ev_proof_refs = [e.get("dependency_proof_refs") for e in law_evidence]
    law_ev_results = [e.get("result") for e in law_evidence]

    # Count unique vs duplicate serialized proof edge references across members, law_evidence,
    # and closure_proof.
    seen_keys: set[tuple[Any, ...]] = set()
    total_occurrences = 0
    duplicate_bytes = 0

    def _visit_ref(ref: Any) -> None:
        nonlocal total_occurrences, duplicate_bytes
        if not isinstance(ref, dict):
            return
        key = _proof_ref_key(ref)
        total_occurrences += 1
        if key in seen_keys:
            duplicate_bytes += len(canonical_bytes(ref))
        else:
            seen_keys.add(key)

    for refs in member_proof_refs:
        for ref in refs:
            _visit_ref(ref)
    for refs in law_ev_proof_refs:
        if isinstance(refs, list):
            for ref in refs:
                _visit_ref(ref)
    for ref in closure_proof.get("edges", []):
        _visit_ref(ref)

    unique_count = len(seen_keys)
    duplication_ratio = (total_occurrences / unique_count) if unique_count else 1.0

    commit_delta_claim_bytes = 0
    commit_delta_total_bytes = 0
    unchanged_value_rewrites = 0
    for path in changed_paths:
        blob = instance.blob_at(head_oid, path)
        if blob is None:
            continue
        commit_delta_total_bytes += len(blob)
        if path.startswith("claims/"):
            commit_delta_claim_bytes += len(blob)
            parent_blob = instance.blob_at(parent_oid, path)
            if parent_blob is not None:
                prev_claim = parse_claim(parent_blob, path=path)
                curr_claim = parse_claim(blob, path=path)
                if (
                    claim_statement_digest(prev_claim.statement)
                    == claim_statement_digest(curr_claim.statement)
                    and prev_claim.lifecycle.state == curr_claim.lifecycle.state
                ):
                    unchanged_value_rewrites += 1

    return {
        "changeset_tag": cs_obj.get("tag"),
        "changeset_bytes": len(cs_raw),
        "changeset_members_bytes": len(canonical_bytes(members)),
        "changeset_member_proof_refs_bytes": len(canonical_bytes(member_proof_refs)),
        "changeset_law_evidence_bytes": len(canonical_bytes(law_evidence)),
        "changeset_law_evidence_proof_refs_bytes": len(canonical_bytes(law_ev_proof_refs)),
        "changeset_law_evidence_result_bytes": len(canonical_bytes(law_ev_results)),
        "duplicate_proof_serialization_bytes": duplicate_bytes,
        "proof_edge_duplication_ratio": duplication_ratio,
        "commit_delta_claim_bytes": commit_delta_claim_bytes,
        "commit_delta_total_bytes": commit_delta_total_bytes,
        "claim_unchanged_value_rewrites": unchanged_value_rewrites,
    }


@contextmanager
def _count_mvcc_scans() -> Iterator[list[int]]:
    scans = [0]
    with pytest.MonkeyPatch.context() as patch:
        orig_mvcc = projection_mvcc.compute_mvcc_table_sums
        orig_typed = projection_typed_sqlite.compute_table_sums

        def _mvcc(*args: Any, **kwargs: Any) -> Any:
            scans[0] += 1
            return orig_mvcc(*args, **kwargs)

        def _typed(*args: Any, **kwargs: Any) -> Any:
            scans[0] += 1
            return orig_typed(*args, **kwargs)

        patch.setattr(projection_mvcc, "compute_mvcc_table_sums", _mvcc)
        patch.setattr(projection_typed_sqlite, "compute_table_sums", _typed)
        yield scans


def _run_measured(
    world: _WorldState,
    state_root: Path,
    changes: list[dict[str, Any]],
    *,
    because: str,
) -> _ScenarioSample:
    parent_oid = world.instance.accepted_coordinate().git_oid
    window: Window
    with _count_mvcc_scans() as scans, counting(state_root) as window:
        outcome = _write(world, changes, because=because)
    head_oid = world.instance.accepted_coordinate().git_oid
    assert head_oid != parent_oid, outcome
    metrics = _measure_generation_bytes(world.instance, parent_oid=parent_oid, head_oid=head_oid)
    return _ScenarioSample(
        work={name: int(window.counts[name]) for name in _WORK_COUNTERS},
        mvcc_full_table_scans=scans[0],
        metrics=metrics,
    )


@pytest.fixture(scope="module")
def session(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Session]:
    root = tmp_path_factory.mktemp("changeset-growth")
    state = root / "state"
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("CRUXIBLE_STATE_ROOT", str(state))
        prefixes = _counters._prefixes  # noqa: SLF001
        patch.setattr(_counters, "_prefixes", lambda path: (*prefixes(path), *_DESCRIPTOR_ALIASES))
        reset_permissions()
        reset_registry()
        reset_runtime_credential_store()
        get_playbill_manager().clear()
        try:
            with trace_sqlite(state):
                small = _build_world(root / "small", label="small", rounds=SMALL_ROUNDS)
                large = _build_world(root / "large", label="large", rounds=LARGE_ROUNDS)
                built = _Session(small=small, large=large)

                for label, world in (("small", small), ("large", large)):
                    step = world.rounds + 1
                    ev_mixed = _file_ev(world.workspace, f"measured mixed round {step}")
                    built.samples.setdefault("mixed_update", {})[label] = _run_measured(
                        world,
                        state,
                        [
                            {
                                "op": "set",
                                "subject": WI1,
                                "field": "accum_metric",
                                "value": "steady",
                                "evidence": ev_mixed,
                            },
                            {
                                "op": "set",
                                "subject": WI1,
                                "field": "replace_metric",
                                "value": "steady",
                                "evidence": ev_mixed,
                            },
                            {
                                "op": "set",
                                "subject": WI2,
                                "field": "measured",
                                "value": step,
                                "evidence": ev_mixed,
                            },
                        ],
                        because=f"Measured mixed update round {step}.",
                    )

                    ev_single = _file_ev(world.workspace, f"measured single revision round {step}")
                    built.samples.setdefault("single_value_revision", {})[label] = _run_measured(
                        world,
                        state,
                        [
                            {
                                "op": "set",
                                "subject": WI2,
                                "field": "measured",
                                "value": step + 100,
                                "evidence": ev_single,
                            }
                        ],
                        because=f"Measured single revision round {step}.",
                    )

                    ev_batch = _file_ev(world.workspace, f"measured shared batch round {step}")
                    built.samples.setdefault("shared_contract_batch", {})[label] = _run_measured(
                        world,
                        state,
                        [
                            {
                                "op": "set",
                                "subject": f"{KIND}/batch-{idx:02d}",
                                "field": "replace_metric",
                                "value": f"batch-v{step}-{idx:02d}",
                                "evidence": ev_batch,
                            }
                            for idx in range(SHARED_BATCH_CLAIMS)
                        ],
                        because=f"Measured shared-contract batch round {step}.",
                    )

                yield built
        finally:
            get_playbill_manager().clear()
            reset_runtime_credential_store()
            reset_registry()
            reset_permissions()


# -- 1. Two-size bounded work & serialized byte laws ----------------------------------


@pytest.mark.parametrize("scenario", _SCENARIOS)
@pytest.mark.parametrize("counter", _WORK_COUNTERS)
def test_per_change_work_stays_bounded_as_history_grows(
    session: _Session, scenario: str, counter: str
) -> None:
    small = session.samples[scenario]["small"]
    large = session.samples[scenario]["large"]
    assert small.mvcc_full_table_scans == 0
    assert large.mvcc_full_table_scans == 0
    s_val = small.work[counter]
    l_val = large.work[counter]
    limit = s_val * _WORK_RATIO + SLACK[counter]
    assert l_val <= limit, (
        f"{scenario} {counter}: {SMALL_ROUNDS} rounds={s_val}, "
        f"{LARGE_ROUNDS} rounds={l_val} (allowed <= {limit:g})"
    )


@pytest.mark.parametrize("scenario", _SCENARIOS)
@pytest.mark.parametrize("metric", _BYTE_METRICS)
def test_serialized_changeset_and_delta_bytes_stay_bounded_as_history_grows(
    session: _Session, scenario: str, metric: str
) -> None:
    small = session.samples[scenario]["small"].metrics
    large = session.samples[scenario]["large"].metrics
    assert small["changeset_tag"] == "playbill-changeset-v4"
    assert large["changeset_tag"] == "playbill-changeset-v4"
    s_val = int(small[metric])
    l_val = int(large[metric])
    limit = s_val * _BYTE_RATIO + _BYTE_SLACK
    assert l_val <= limit, (
        f"{scenario} {metric}: {SMALL_ROUNDS} rounds={s_val} B, "
        f"{LARGE_ROUNDS} rounds={l_val} B (allowed <= {limit:g} B)"
    )


@pytest.mark.parametrize("scenario", _SCENARIOS)
def test_zero_duplicate_proof_serialization_and_zero_unchanged_claim_rewrites(
    session: _Session, scenario: str
) -> None:
    for size in ("small", "large"):
        metrics = session.samples[scenario][size].metrics
        assert metrics["duplicate_proof_serialization_bytes"] == 0, (scenario, size, metrics)
        assert metrics["proof_edge_duplication_ratio"] == 1.0, (scenario, size, metrics)
        assert metrics["claim_unchanged_value_rewrites"] == 0, (scenario, size, metrics)


# -- 2. Material same-value evidence preservation & lifecycle -------------------------


def _effective_claim(world: _WorldState, claim_ref: str) -> ClaimArtifact:
    head = world.instance.accepted_coordinate()
    full_id = service_playbill_get(
        world.instance, request=GetRequest(ref=claim_ref, full_ids=True), access=_ACCESS
    ).card
    assert full_id is not None and hasattr(full_id, "claim")
    claim_id = str(full_id.claim)  # type: ignore[union-attr]
    raw = world.instance.blob_at(head.git_oid, claim_path(claim_id))
    assert raw is not None
    return claim_with_active_attachments(
        world.instance, head, parse_claim(raw, path=claim_path(claim_id))
    )


def test_material_same_value_evidence_preservation_and_lifecycle(session: _Session) -> None:
    """Distinct same-value evidence persists; duplicates stay no-ops; replace never resurrects."""

    world = session.large
    # 1 initial + LARGE_ROUNDS warmup + 1 measured mixed_update round = LARGE_ROUNDS + 2.
    expected_count = LARGE_ROUNDS + 2
    store = world.instance.body_store()
    head = world.instance.accepted_coordinate()

    for claim_ref in (world.accum_claim_id, world.replace_claim_id):
        ev_resp = service_playbill_get(
            world.instance,
            request=GetRequest(ref=claim_ref, detail="evidence"),
            access=_ACCESS,
        )
        assert ev_resp.evidence is not None
        captures = ev_resp.evidence.captures  # type: ignore[union-attr]
        assert len(captures) == expected_count
        assert len({item.capture for item in captures}) == expected_count
        assert len({item.citation_id for item in captures}) == expected_count
        effective = _effective_claim(world, claim_ref)
        assert len(effective.backing.citations) == expected_count
        assert len(effective.backing.capture_digests) == expected_count
        # Every stored Capture envelope verifies cleanly from CAS.
        for digest in effective.backing.capture_digests:
            env = parse_capture_envelope(store.read(digest, access=_ACCESS))
            assert env.commitment.digest
        with world.instance.bind_accepted_projection(head) as proj:
            rows = proj.typed.connection.execute(
                "SELECT COUNT(DISTINCT capture_digest) FROM citation_uses "
                "WHERE owner_kind = 'Claim' AND owner_key = ?",
                (effective.identity.qualified,),
            ).fetchall()
            assert int(rows[0][0]) == expected_count

    # Exact duplicate restatement (same value + already-cited capture) is an idempotent no-op.
    latest_capture = (
        _effective_claim(world, world.accum_claim_id).backing.citations[-1].capture_digest
    )
    head_before_dup = world.instance.accepted_coordinate().git_oid
    dup = _write(
        world,
        [
            {
                "op": "set",
                "subject": WI1,
                "field": "accum_metric",
                "value": "steady",
                "evidence": {
                    "kind": "capture",
                    "capture": f"CAP-{latest_capture.partition(':')[2][:12]}",
                },
            }
        ],
        because="Exact duplicate capture restatement.",
        expected_status="unchanged",
    )
    assert dup.changes[0].already_live is True
    assert world.instance.accepted_coordinate().git_oid == head_before_dup

    # Replace A -> B -> A drops superseded attachments and NEVER resurrects them on return to A.
    ev_b = _file_ev(world.workspace, "replace transition to B")
    _write(
        world,
        [
            {
                "op": "set",
                "subject": WI1,
                "field": "replace_metric",
                "value": "changed",
                "evidence": ev_b,
            }
        ],
        because="Replace steady -> changed.",
    )
    assert len(_effective_claim(world, world.replace_claim_id).backing.citations) == 1
    ev_a2 = _file_ev(world.workspace, "replace return to steady")
    _write(
        world,
        [
            {
                "op": "set",
                "subject": WI1,
                "field": "replace_metric",
                "value": "steady",
                "evidence": ev_a2,
            }
        ],
        because="Replace changed -> steady.",
    )
    after_return = _effective_claim(world, world.replace_claim_id)
    assert len(after_return.backing.citations) == 1
    ev_return_resp = service_playbill_get(
        world.instance,
        request=GetRequest(ref=world.replace_claim_id, detail="evidence"),
        access=_ACCESS,
    )
    assert ev_return_resp.evidence is not None
    assert len(ev_return_resp.evidence.captures) == 1  # type: ignore[union-attr]

    # Accumulate A -> B keeps every prior capture plus the new one.
    ev_acc_b = _file_ev(world.workspace, "accumulate transition to changed")
    _write(
        world,
        [
            {
                "op": "set",
                "subject": WI1,
                "field": "accum_metric",
                "value": "changed",
                "evidence": ev_acc_b,
            }
        ],
        because="Accumulate steady -> changed.",
    )
    assert (
        len(_effective_claim(world, world.accum_claim_id).backing.citations) == expected_count + 1
    )

    # Rebind R1 (retiring an attachment without rewriting Claim) and R2 (replacing inline citation).
    ev_att = _file_ev(world.workspace, "rebind attachment target")
    _write(
        world,
        [
            {
                "op": "set",
                "subject": WI1,
                "field": "replace_metric",
                "value": "steady",
                "evidence": ev_att,
            }
        ],
        because="Attach second citation for R1/R2 rebind.",
    )
    head_r1_before = world.instance.accepted_coordinate()
    raw_before = world.instance.blob_at(
        head_r1_before.git_oid, claim_path(after_return.identity.name)
    )
    assert raw_before is not None
    inline_cit = parse_claim(
        raw_before, path=claim_path(after_return.identity.name)
    ).backing.citations[0]
    merged_before = _effective_claim(world, world.replace_claim_id)
    att_cit = next(
        c for c in merged_before.backing.citations if c.citation_id != inline_cit.citation_id
    )

    ev_r1 = _file_ev(world.workspace, "rebind R1 fresh evidence")
    _write(
        world,
        [
            {
                "op": "rebind",
                "target": world.replace_claim_id,
                "citation": att_cit.citation_id.partition(":")[2][:12],
                "evidence": ev_r1,
            }
        ],
        because="Rebind attachment citation (R1).",
    )
    head_r1_after = world.instance.accepted_coordinate()
    assert (
        world.instance.blob_at(head_r1_after.git_oid, claim_path(after_return.identity.name))
        == raw_before
    )
    merged_after_r1 = _effective_claim(world, world.replace_claim_id)
    assert len(merged_after_r1.backing.citations) == 2
    assert att_cit.citation_id not in {c.citation_id for c in merged_after_r1.backing.citations}

    r1_new_cit = next(
        c for c in merged_after_r1.backing.citations if c.citation_id != inline_cit.citation_id
    )
    _write(
        world,
        [
            {
                "op": "rebind",
                "target": world.replace_claim_id,
                "citation": inline_cit.citation_id.partition(":")[2][:12],
                "evidence": {
                    "kind": "capture",
                    "capture": f"CAP-{r1_new_cit.capture_digest.partition(':')[2][:12]}",
                },
            }
        ],
        because="Rebind inline citation onto held attachment (R2).",
    )
    merged_after_r2 = _effective_claim(world, world.replace_claim_id)
    assert tuple(merged_after_r2.backing.citations) == (r1_new_cit,)


# -- 3. Frozen v3 changeset verifier & mixed v3 + v4 cold replay ----------------------


def test_frozen_v3_changeset_verifier_and_mixed_v3_v4_cold_replay(tmp_path: Path) -> None:
    """Frozen playbill-changeset-v3 verifies cleanly alongside v4 and ClaimEvidenceAttachments."""

    instance, _owner = initialize_local(tmp_path)
    base1 = instance.accepted_coordinate()
    tree1 = instance.tree_at(base1.git_oid)
    body1 = instance.store_document_body(b"# Historical v3 record\n")
    shell1 = DocumentShell(
        identity="document:scale-v3-doc",
        document_kind="design",
        title="Scale v3 doc",
        media_type="text/markdown",
        body_digest=body1.digest,
        authority=DocumentAuthority(required_tier="graph_write"),
        governance_scope=("project:playbill",),
        lifecycle=DocumentLifecycle(revision=1),
    )
    eval_v3 = evaluate_proposal_tree(
        base_tree=tree1,
        current_tree=tree1,
        proposed_tree={**tree1, "documents/scale-v3-doc.json": render_document(shell1)},
        current=base1,
        bodies=instance.body_store(),
        timestamp="2026-12-03T12:00:00.000000Z",
        rebased=False,
        actor_id="owner",
        candidate_record_tag="playbill-validated-candidate-v3",
    )
    assert eval_v3.candidate is not None and not eval_v3.diagnostics
    rec_v3 = build_change_set_record(
        eval_v3.candidate,
        sequence=1,
        approvals=(),
        actor_binding=ChangeActorBinding(actor_id="owner"),
    )
    assert rec_v3.tag == "playbill-changeset-v3"
    raw_v3 = render_change_set(rec_v3)
    reparsed_v3 = parse_change_set_record(raw_v3, path="changesets/cs-00000000000000000001.json")
    assert reparsed_v3 == rec_v3
    assert render_change_set(reparsed_v3) == raw_v3

    # Tampering with v3 digest must refuse cleanly.
    tampered = json.loads(raw_v3)
    tampered["changeset_digest"] = "sha256:" + "0" * 64
    with pytest.raises(SettlementIntegrityError):
        parse_change_set_record(
            canonical_bytes(tampered) + b"\n",
            path="changesets/cs-00000000000000000001.json",
        )

    # Commit generation with v3 receipt, then v4 Claim + v4 ClaimEvidenceAttachment generations.
    settled_v3 = instance.settle_and_activate(
        base=base1,
        candidate_tree=eval_v3.tree,
        candidate=eval_v3.candidate,
        approvals=(),
        actor_binding=ChangeActorBinding(actor_id="owner"),
        proposal_actor_id="owner",
    )
    assert settled_v3.status == "accepted"

    seed_write_vocabulary(instance, actor_id="owner")
    workspace = tmp_path / "ws"
    (workspace / ".cruxible").mkdir(parents=True, exist_ok=True)
    (workspace / ".cruxible" / "files.yaml").write_text(_REPORTS_CATALOG, encoding="utf-8")
    caller = WriteCaller(actor=OWNER, may_approve=True, may_activate=True)

    for idx, text in enumerate(("replay obs 1", "replay obs 2")):
        req = WriteRequest.model_validate(
            {
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "measured",
                        "value": 42,
                        "evidence": _file_ev(workspace, text),
                    }
                ],
                "because": f"Mixed replay step {idx}.",
                "accept": "if_allowed",
                "surface": "sdk",
            }
        )
        res = service_playbill_write(instance, request=req, caller=caller)
        assert res.status == "accepted", res

    expected_coord = instance.accepted_coordinate()
    # Delete projection checkpoint to force full genesis-to-HEAD replay over v3 + v4 + attachments.
    checkpoint_path(instance._checkpoint_directory(instance.root)).unlink(missing_ok=True)
    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert reopened.accepted_coordinate() == expected_coord

    history = reopened.accepted_history()
    tags = [entry.record.tag for entry in history if entry.record is not None]
    assert "playbill-changeset-v3" in tags
    assert "playbill-changeset-v4" in tags
    assert tags[-1] == "playbill-changeset-v4"


def test_evidence_states_constant_vm_steps_across_citation_history_on_mvcc(
    tmp_path: Path,
) -> None:
    """Cover W3D R1 #6a: evidence_states stays O(1) on MVCC delta connections at 4/40/400 uses."""

    from cruxible_core.indexes.evidence.evidence_counts import (
        apply_independent_evidence_deltas,
        evidence_states,
        rebuild_evidence_counts,
        replace_independent_evidence_counts,
    )
    from cruxible_core.indexes.mvcc import (
        _MVCCDeltaConnection,
        _seed_stat1,
        mvcc_complete_schema_sql,
    )

    vm_steps_by_size: dict[int, int] = {}
    for citation_count in (4, 40, 400):
        db_path = tmp_path / f"mvcc_{citation_count}.sqlite"
        import sqlite3

        raw = sqlite3.connect(str(db_path))
        try:
            raw.executescript(mvcc_complete_schema_sql())
            _seed_stat1(raw)
            delta = _MVCCDeltaConnection(raw, mvcc_gen=0, head_fast_path=True)
            claim_id = "Claim:CLM-scale-ev"
            delta.execute(
                "INSERT INTO claims ("
                "identity,path,artifact_digest,format_tag,lifecycle,revision,predecessor_digest,"
                "statement_digest,claim_type_identity,claim_type_digest,"
                "subject_path,subject_selector_scheme,subject_selector_value,"
                "predicate,qualifier,role,object_kind,"
                "object_path,object_selector_scheme,object_selector_value,"
                "literal_type,literal_text,literal_boolean,literal_integer_text,"
                "literal_digest,none_of,effective_from_us,effective_until_us,"
                "shell_context_digest"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    claim_id,
                    "claims/CLM-scale-ev.json",
                    "sha256:" + "a" * 64,
                    "playbill-claim-v6",
                    "live",
                    1,
                    None,
                    "sha256:" + "c" * 64,
                    "ClaimType:demo.metric",
                    "sha256:" + "d" * 64,
                    "subjects/demo/s1.json",
                    "id",
                    "s1",
                    "demo.metric",
                    None,
                    "fact",
                    "literal",
                    None,
                    None,
                    None,
                    "string",
                    "steady",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                ),
            )
            delta.execute(
                "INSERT INTO source_references VALUES "
                "(?,'cas',NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,"
                "NULL,NULL,NULL,NULL,NULL,?,NULL,NULL)",
                ("src-1", "sha256:" + "1" * 64),
            )
            for idx in range(citation_count):
                cap_hex = f"{idx + 1:064x}"
                cap = f"sha256:{cap_hex}"
                delta.execute(
                    "INSERT INTO captures VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        cap,
                        "sha256:" + "2" * 64,
                        cap,
                        "10",
                        None,
                        "src-1",
                        "Provider:p",
                        idx,
                        "exact_bytes",
                        cap,
                    ),
                )
                delta.execute(
                    "INSERT INTO citation_uses VALUES ('Claim',?,?,?,?,?)",
                    (claim_id, f"cit-{idx:04d}", cap, "independent", "evidence"),
                )
            replace_independent_evidence_counts(delta, [claim_id], {claim_id: citation_count})
            # Incremental +1 delta mimics post-insert publication check on _MVCCDeltaConnection.
            extra_cap = f"sha256:{citation_count + 999:064x}"
            delta.execute(
                "INSERT INTO captures VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    extra_cap,
                    "sha256:" + "2" * 64,
                    extra_cap,
                    "10",
                    None,
                    "src-1",
                    "Provider:p",
                    citation_count + 1,
                    "exact_bytes",
                    extra_cap,
                ),
            )
            delta.execute(
                "INSERT INTO citation_uses VALUES ('Claim',?,?,?,?,?)",
                (claim_id, "cit-extra", extra_cap, "independent", "evidence"),
            )
            apply_independent_evidence_deltas(delta, {claim_id: 1})

            steps = 0

            def _progress() -> int:
                nonlocal steps
                steps += 1
                return 0

            raw.set_progress_handler(_progress, 1)
            try:
                states = evidence_states(delta, [claim_id])
            finally:
                raw.set_progress_handler(None, 0)
            assert states == {claim_id: ("demo.metric", True)}
            vm_steps_by_size[citation_count] = steps

            # Verify parity with cold rebuild_evidence_counts.
            rebuild_evidence_counts(delta)
            assert evidence_states(delta, [claim_id]) == {claim_id: ("demo.metric", True)}
            assert delta.execute(
                "SELECT amount FROM claim_independent_evidence_counts WHERE claim_identity=?",
                (claim_id,),
            ).fetchone() == (citation_count + 1,)
        finally:
            raw.close()

    # Constant VM steps across 4 -> 40 -> 400 citations (no linear scan over citation_uses).
    assert vm_steps_by_size[40] <= int(vm_steps_by_size[4] * 1.25) + 10, vm_steps_by_size
    assert vm_steps_by_size[400] <= int(vm_steps_by_size[4] * 1.25) + 10, vm_steps_by_size


def test_facts_derivation_does_not_reload_attachment_blobs(
    session: _Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover W3D R1 #6b: facts derivation & citation commitments never reload attachment blobs."""

    from datetime import UTC, datetime

    from cruxible_core.consumers.next.facts import _claim_facts
    from cruxible_core.indexes.projection import AcceptedCoordinate
    from cruxible_core.service.evidence import attachments as attachments_mod
    from cruxible_core.service.evidence.evidence import ClaimVerdictReadContext

    world = session.large
    head = world.instance.accepted_coordinate()
    card = service_playbill_get(
        world.instance, request=GetRequest(ref=world.accum_claim_id, full_ids=True), access=_ACCESS
    ).card
    assert card is not None and hasattr(card, "claim")
    claim_p = claim_path(str(card.claim))
    raw = world.instance.blob_at(head.git_oid, claim_p)
    assert raw is not None
    claim = parse_claim(raw, path=claim_p)

    # Confirm the Claim actually has >= LARGE_ROUNDS active attachments.
    active = attachments_mod.active_claim_evidence_attachments(
        world.instance, head, claim.identity.qualified
    )
    assert len(active) >= LARGE_ROUNDS

    # Any call to active_claim_evidence_attachments / claim_with_active_attachments during
    # facts derivation would reload every attachment Git blob linearly — forbid it!
    def _forbid(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("facts derivation must not reload attachment Git blobs")

    monkeypatch.setattr(attachments_mod, "active_claim_evidence_attachments", _forbid)
    monkeypatch.setattr(attachments_mod, "claim_with_active_attachments", _forbid)

    ctx = ClaimVerdictReadContext(world.instance, head)
    with world.instance.accepted_history_reader(
        at=AcceptedCoordinate.from_internal(head)
    ) as history_reader:
        facts = _claim_facts(
            world.instance,
            ctx,
            claim,
            at=datetime.now(UTC),
            stored=None,
            claim_types={},
            history_reader=history_reader,
            strict=True,
        )
    assert facts.row["claim_id"] == claim.identity.qualified
    assert facts.row["visible"] == 1
    backing_reads = [key for key in facts.reads if key.startswith("backing:")]
    assert len(backing_reads) >= LARGE_ROUNDS + 1
    assert len(facts.citations) >= LARGE_ROUNDS + 1
    assert facts.unavailable_citations == ()


def test_candidate_and_changeset_v4_gated_by_compiler_revision(tmp_path: Path) -> None:
    """Cover W3D R1 #7: rev 73-76 defaults to v3 and refuses v4; rev 77 defaults to v4."""

    from cruxible_client.contracts.errors import ProposalIntegrityError
    from cruxible_core.compiler.compiler import COMPILER_REVISION_76
    from cruxible_core.proposals.settlement import prepare_generation

    instance, _owner = initialize_local(tmp_path)
    base_rev77 = instance.accepted_coordinate()
    tree = instance.tree_at(base_rev77.git_oid)
    body = instance.store_document_body(b"# Compiler revision gating doc\n")
    shell = DocumentShell(
        identity="document:rev-gate-doc",
        document_kind="design",
        title="Rev gate doc",
        media_type="text/markdown",
        body_digest=body.digest,
        authority=DocumentAuthority(required_tier="graph_write"),
        governance_scope=("project:playbill",),
        lifecycle=DocumentLifecycle(revision=1),
    )
    proposed = {**tree, "documents/rev-gate-doc.json": render_document(shell)}

    # Rev 77 default produces v4 candidate + v4 changeset.
    eval_77 = evaluate_proposal_tree(
        base_tree=tree,
        current_tree=tree,
        proposed_tree=proposed,
        current=base_rev77,
        bodies=instance.body_store(),
        timestamp="2026-12-03T12:00:00.000000Z",
        rebased=False,
        actor_id="owner",
    )
    assert eval_77.candidate is not None
    assert eval_77.candidate.tag == "playbill-validated-candidate-v4"
    cs_77 = build_change_set_record(
        eval_77.candidate,
        sequence=1,
        approvals=(),
        actor_binding=ChangeActorBinding(actor_id="owner"),
    )
    assert cs_77.tag == "playbill-changeset-v4"

    # Simulated rev 76 base coordinate defaults to v3 candidate + v3 changeset.
    base_rev76 = base_rev77.model_copy(update={"compiler": COMPILER_REVISION_76})
    eval_76 = evaluate_proposal_tree(
        base_tree=tree,
        current_tree=tree,
        proposed_tree=proposed,
        current=base_rev76,
        bodies=instance.body_store(),
        timestamp="2026-12-03T12:00:00.000000Z",
        rebased=False,
        actor_id="owner",
    )
    assert eval_76.candidate is not None and not eval_76.diagnostics
    assert eval_76.candidate.tag == "playbill-validated-candidate-v3"
    cs_76 = build_change_set_record(
        eval_76.candidate,
        sequence=1,
        approvals=(),
        actor_binding=ChangeActorBinding(actor_id="owner"),
    )
    assert cs_76.tag == "playbill-changeset-v3"

    # Explicitly forcing v4 on rev 76 refuses at evaluation and settlement.
    with pytest.raises(ProposalIntegrityError, match="revision 77"):
        evaluate_proposal_tree(
            base_tree=tree,
            current_tree=tree,
            proposed_tree=proposed,
            current=base_rev76,
            bodies=instance.body_store(),
            timestamp="2026-12-03T12:00:00.000000Z",
            rebased=False,
            actor_id="owner",
            candidate_record_tag="playbill-validated-candidate-v4",
        )
    with pytest.raises(SettlementIntegrityError, match="revision 77"):
        prepare_generation(
            instance._ledger,
            base=base_rev76,
            candidate_tree=eval_77.tree,
            candidate=eval_77.candidate,
            approval_submissions=(),
            actor_binding=ChangeActorBinding(actor_id="owner"),
            proposal_actor_id="owner",
            bodies=instance.body_store(),
            sequence=1,
        )


def test_subject_history_page_skips_retired_attachments_at_two_scales(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enforces dev.law/per-change-cost-invariant-at-scale on Subject detail='history'
    under retired ClaimEvidenceAttachment churn (SMALL_ROUNDS vs LARGE_ROUNDS retired
    attachments on one Claim, constant live backing, limit=1 page).
    """
    from cruxible_client.contracts import claim_evidence_attachments as cea_mod
    from cruxible_client.contracts.get_reads import GetFieldReobserved

    state = tmp_path / "state"
    measured: dict[int, dict[str, int]] = {}
    with monkeypatch.context() as patch:
        patch.setenv("CRUXIBLE_STATE_ROOT", str(state))
        prefixes = _counters._prefixes  # noqa: SLF001
        patch.setattr(_counters, "_prefixes", lambda path: (*prefixes(path), *_DESCRIPTOR_ALIASES))
        reset_permissions()
        reset_registry()
        reset_runtime_credential_store()
        get_playbill_manager().clear()
        try:
            with trace_sqlite(state):
                for rounds in (SMALL_ROUNDS, LARGE_ROUNDS):
                    world = _build_world(
                        tmp_path / f"hist-ret-{rounds}",
                        label=f"hist_ret_{rounds}",
                        rounds=rounds,
                    )
                    # Flip replace_claim_id once under revision_evidence='replace' to retire all
                    # `rounds` attachments, then add one fresh live attachment so live backing and
                    # the top limit=1 event are identical at SMALL_ROUNDS and LARGE_ROUNDS.
                    ev_flip = _file_ev(world.workspace, f"flip value after {rounds} attachments")
                    _write(
                        world,
                        [
                            {
                                "op": "set",
                                "subject": WI1,
                                "field": "replace_metric",
                                "value": "flipped",
                                "evidence": ev_flip,
                            }
                        ],
                        because="Retire accumulated attachments via value replacement.",
                    )
                    ev_final = _file_ev(world.workspace, f"final live attachment after {rounds}")
                    _write(
                        world,
                        [
                            {
                                "op": "set",
                                "subject": WI1,
                                "field": "replace_metric",
                                "value": "flipped",
                                "evidence": ev_final,
                            }
                        ],
                        because="Attach final live evidence after retirement.",
                    )

                    # Warm once so cold change-set record / admission parses do not skew counts.
                    warm = service_playbill_get(
                        world.instance,
                        request=GetRequest(
                            ref=WI1, detail="history", field="replace_metric", limit=1
                        ),
                        access=_ACCESS,
                    )
                    assert warm.history is not None and len(warm.history.events) == 1
                    assert isinstance(warm.history.events[0], GetFieldReobserved)

                    requested_paths = 0
                    parse_calls = 0
                    orig_blobs_at = world.instance.blobs_at
                    orig_parse = cea_mod.parse_claim_evidence

                    def _counting_blobs_at(
                        git_oid: str, paths: Any, _orig: Any = orig_blobs_at
                    ) -> Any:
                        nonlocal requested_paths
                        path_tuple = tuple(paths)
                        requested_paths += len(path_tuple)
                        return _orig(git_oid, path_tuple)

                    def _counting_parse(*args: Any, _orig: Any = orig_parse, **kwargs: Any) -> Any:
                        nonlocal parse_calls
                        parse_calls += 1
                        return _orig(*args, **kwargs)

                    with monkeypatch.context() as mp:
                        mp.setattr(world.instance, "blobs_at", _counting_blobs_at)
                        mp.setattr(cea_mod, "parse_claim_evidence", _counting_parse)
                        with counting(state) as window:
                            res = service_playbill_get(
                                world.instance,
                                request=GetRequest(
                                    ref=WI1, detail="history", field="replace_metric", limit=1
                                ),
                                access=_ACCESS,
                            )
                    assert res.history is not None and len(res.history.events) == 1
                    assert isinstance(res.history.events[0], GetFieldReobserved)
                    assert not window.unexplained, window.unexplained[:5]
                    assert window.counts["sql_statements"] > 0
                    assert window.counts["sql_vm_steps"] > 0
                    measured[rounds] = {
                        **{name: window.counts[name] for name in _WORK_COUNTERS},
                        "blobs_at_paths": requested_paths,
                        "attachment_parses": parse_calls,
                    }
                    world.instance._accepted_history_index.close()
        finally:
            get_playbill_manager().clear()
            reset_registry()
            reset_runtime_credential_store()
            reset_permissions()

    small = measured[SMALL_ROUNDS]
    large = measured[LARGE_ROUNDS]
    assert small["blobs_at_paths"] == large["blobs_at_paths"] == 3, (small, large)
    assert small["attachment_parses"] == large["attachment_parses"] == 1, (small, large)
    for counter in ("git_blob_reads", "claim_parses", "projection_binds"):
        assert large[counter] <= small[counter] * _WORK_RATIO + SLACK[counter], (
            f"subject history retired-attachment {counter}: "
            f"SMALL({SMALL_ROUNDS})={small[counter]}, LARGE({LARGE_ROUNDS})={large[counter]}"
        )
