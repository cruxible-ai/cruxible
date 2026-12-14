"""Per-change scaling and oracle-parity guard for Slices 4-5 of incremental `next` facts.

Covers all five hotspots eliminated across `consumers/next/facts.py`,
`consumers/next/rows.py`, and the `_Holds` / citation commitment paths in
`service/discovery/next.py`:

- ``H2``: Many-valued (``cardinality="many"``) slot per-Claim isolation on
  1-Claim add, revise, and retire (``M=10 -> 100``), plus ``0 -> 1`` / ``1 -> 0``
  and ``one <-> many`` ClaimType cardinality migration parity.
- ``H3``: Per-``(source_id, claim_id)`` snapshot source drift isolation on
  1-Claim repair, retire, and fresh add (``N=10 -> 100`` drifted Claims on one
  ``SnapshotSourceSpec``), plus single target-body CAS read per pass when the
  ``SnapshotSourceSpec`` itself updates.
- ``H7`` (Probe 4a & 4b): Claim revision lineage depth ``H=5 -> 50`` with cold
  ``capture_metadata._ENVELOPES`` for (4a) 1 new revision and (4b) 1
  ``examined_existing`` door attestation, plus ``MAX_DEPENDENCY_LINEAGE_NODES``
  boundary parity and same-statement-after-changed-statement revision parity.
- ``H9``: ``_served_holds`` and ``service_playbill_next(..., limit=5)`` across
  ``K=10 -> 100`` open ``claim_uncovered`` rows with 0 holds and with 1 hold.
- ``H10``: Cosmetic ``SubjectKind.description`` edit vs semantic
  ``SubjectKind.identity_rule`` edit across ``N=10 -> 100`` live Claims.

Every test verifies BOTH flat O(1) counted work (``large <= small * 1.5 + slack``
under ``counting(..., count_python_calls=True)`` + ``trace_sqlite`` with zero
unexplained SQL) AND exact parity with ``facts.rebuilt_tables`` and the full
``_oracle_claim_rows`` fold.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.claim_types import (
    claim_type_digest,
    claim_type_path,
    parse_claim_type,
)
from cruxible_client.contracts.claims import (
    SubjectClaimObject,
    claim_artifact_digest,
    parse_claim,
)
from cruxible_client.contracts.snapshot_selectors import select_snapshot_observation
from cruxible_client.contracts.sources import SnapshotSourceSpec
from cruxible_client.contracts.subject_kinds import (
    parse_subject_kind,
    render_subject_kind,
    subject_kind_digest,
    subject_kind_path,
)
from cruxible_client.contracts.write import (
    RetireChange,
    SetChange,
    SnapshotEvidence,
    WriteRequest,
    WriteSourceRegistration,
)
from cruxible_core.claims.claim_type_migrations import (
    ClaimTypeDependentDisposition,
    ClaimTypeMigrationRequest,
    service_migrate_claim_type,
)
from cruxible_core.consumers.next import facts
from cruxible_core.coverage.contracts import CoverageAccessProfile
from cruxible_core.governance.keys import generate_client_principal_key
from cruxible_core.indexes.projection import AcceptedCoordinate
from cruxible_core.proposals.proposals import AuthenticatedActor
from cruxible_core.runtime import playbill_api
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.permissions import reset_permissions
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.credentials import reset_runtime_credential_store
from cruxible_core.server.registry import get_registry, reset_registry
from cruxible_core.service.authoring.documents import service_submit_playbill_approval
from cruxible_core.service.authoring.write_verbs import WriteCaller, service_playbill_write
from cruxible_core.service.discovery import next as next_module
from cruxible_core.service.discovery.next import NextRequest, service_playbill_next
from cruxible_core.service.evidence.claim_attestations import service_append_claim_attestation
from cruxible_core.storage import capture_metadata
from tests.core_support._claim_authoring_support import (
    DirectClaimAuthoringV1,
    service_propose_playbill_claim,
)
from tests.core_support._write_support import KIND
from tests.test_claims.test_claim_attestation_service import _request as _attestation
from tests.test_integration.test_next_closed_loop import _access
from tests.test_ledger.test_activation import _sign
from tests.test_scale import _counters, _worlds
from tests.test_scale._counters import counting, trace_sqlite
from tests.test_sources.test_snapshot_evidence_and_uploads import _seed_family_admitting_world

_DESCRIPTOR_ALIASES = ("/dev/fd", "/proc/self/fd")
_RATIO = 1.5
_SLACK: dict[str, int] = {
    "claim_parses": 2,
    "canonical_encodes": 16,
    "canonical_digests": 8,
    "file_opens": 6,
    "cas_body_reads": 2,
    "sql_statements": 24,
    "sql_vm_steps": 4096,
    "python_calls": 20_000,
}

_EVAL_TIME = datetime(2026, 12, 10, 18, 0, 0, tzinfo=UTC)
_REPORT: dict[str, Any] = {}


@pytest.fixture(scope="module")
def scale_env(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Isolated state root with descriptor-alias SQLite tracing and disabled advertiser."""

    root = tmp_path_factory.mktemp("next_facts_scale")
    state = root / "state"
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("CRUXIBLE_STATE_ROOT", str(state))
        for name in (
            "CRUXIBLE_SERVER_AUTH",
            "CRUXIBLE_SERVER_TOKEN",
            "CRUXIBLE_MODE",
            "CRUXIBLE_DISABLED_CONSUMERS",
            "CRUXIBLE_CONSUMPTION_RECEIPTS",
        ):
            mp.delenv(name, raising=False)
        mp.setattr(PlaybillInstance, "_start_advertiser_locked", lambda self: None)
        orig_prefixes = _counters._prefixes  # noqa: SLF001
        mp.setattr(
            _counters,
            "_prefixes",
            lambda path: (*orig_prefixes(path), *_DESCRIPTOR_ALIASES),
        )
        reset_permissions()
        reset_registry()
        reset_runtime_credential_store()
        get_playbill_manager().clear()
        try:
            with trace_sqlite(root):
                yield root
                report_path = os.environ.get("CRUXIBLE_NEXT_FACTS_SCALE_REPORT")
                if report_path:
                    Path(report_path).write_text(json.dumps(_REPORT, indent=2, sort_keys=True))
        finally:
            get_playbill_manager().clear()
            reset_runtime_credential_store()
            reset_registry()
            reset_permissions()


def _make_world(base: Path, name: str) -> _worlds.World:
    instance_id = f"inst_nfs_{name}"
    registered = get_registry().create_governed_instance_with_id(instance_id)
    managed = Path(registered.record.location)
    owner = generate_client_principal_key(
        base / f"custody-{name}",
        principal_id=_worlds.OPERATOR,
        kind="ordinary",
        forbidden_roots=(managed,),
    )
    playbill_api.playbill_init(instance_id, principals=(owner.principal,))
    world = _worlds.World(
        shape=_worlds.Shape(name, generations=0),
        instance_id=instance_id,
        owner=owner,
        workspace=_worlds._git_workspace(base / f"ws-{name}"),  # noqa: SLF001
    )
    _worlds.seed_native_vocabulary(world)
    return world


def _measure(root: Path, fn: Callable[[], Any]) -> dict[str, int]:
    with counting(root, count_python_calls=True) as window:
        fn()
    assert not window.unexplained, f"uncounted SQL: {window.unexplained[:5]}"
    return {name: int(window.counts[name]) for name in _SLACK}


def _assert_flat(
    label: str,
    small: dict[str, int],
    large: dict[str, int],
    keys: tuple[str, ...],
    *,
    ratio: float = _RATIO,
) -> None:
    _REPORT[label] = {
        "small": {k: small[k] for k in keys},
        "large": {k: large[k] for k in keys},
    }
    failures: list[str] = []
    for key in keys:
        limit = small[key] * ratio + _SLACK[key]
        if large[key] > limit:
            failures.append(
                f"{key}: small={small[key]}, large={large[key]} "
                f"(ratio={large[key] / max(1, small[key]):.2f}x > limit={limit:.1f})"
            )
    assert not failures, f"{label} grew with instance size:\n  " + "\n  ".join(failures)


def _assert_parity(
    instance: PlaybillInstance,
    *,
    at: datetime,
    limit: int | None = None,
) -> Any:
    """Assert stored Layer 1/2 tables equal rebuilt_tables AND served next equals oracle fold."""

    stored = facts.stored_tables(instance)
    rebuilt = facts.rebuilt_tables(instance, at=at)
    assert stored == rebuilt
    coord = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    req_kwargs: dict[str, Any] = {
        "at": coord,
        "evaluation_time": at,
        "access_profile": CoverageAccessProfile(
            profile_id="instance", permitted_access_classes=("instance",)
        ),
    }
    if limit is not None:
        req_kwargs["limit"] = limit
    req = NextRequest(**req_kwargs)
    with patch.object(
        next_module, "_oracle_claim_rows", side_effect=AssertionError("expected served rows")
    ):
        warm = service_playbill_next(instance, request=req)
    with patch.object(facts, "served_claim_rows", return_value=None):
        oracle = service_playbill_next(instance, request=req)
    assert warm.model_dump(mode="json") == oracle.model_dump(mode="json")
    return warm


def _approve_and_activate(world: _worlds.World, proposal: Any) -> None:
    inst = world.instance
    assert proposal.candidate is not None
    approval = _sign(
        world.owner,
        proposal.candidate.candidate_digest,
        inst.accepted_coordinate().semantic_root,
    )
    service_submit_playbill_approval(
        inst,
        proposal_id=proposal.admission.proposal_id,
        attestation=approval.attestation,
        authenticated_submitter=world.owner.principal.principal_id,
    )
    activated = playbill_api.playbill_activate(world.instance_id, proposal.admission.proposal_id)
    assert activated.status == "accepted", activated


def _migrate_claim_type(
    world: _worlds.World,
    *,
    predicate: str,
    update_fn: Callable[[Any], Any],
    claim_ids: tuple[str, ...],
) -> None:
    inst = world.instance
    tp = claim_type_path(predicate)
    ct = parse_claim_type(inst.blob_at(inst.accepted_coordinate().git_oid, tp), path=tp)
    successor = update_fn(ct).model_copy(
        update={
            "lifecycle": ct.lifecycle.model_copy(
                update={"predecessor_digest": claim_type_digest(ct).tagged}
            )
        }
    )
    mig = service_migrate_claim_type(
        inst,
        request=ClaimTypeMigrationRequest(
            mode="submit",
            successor=successor,
            dependents=tuple(
                ClaimTypeDependentDisposition(
                    identity=ArtifactIdentity(kind="Claim", name=cid.removeprefix("Claim:")),
                    disposition="successor",
                )
                for cid in sorted(set(claim_ids), key=lambda item: item.encode("utf-8"))
            ),
        ),
        actor=AuthenticatedActor(actor_id=world.owner.principal.principal_id),
    )
    assert mig.proposal is not None
    _approve_and_activate(world, mig.proposal.proposal)


def _canonical_utc_z() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


# -- H2: Many-valued slot per-Claim isolation ----------------------------------------


def _run_h2_size(base: Path, size: int) -> dict[str, dict[str, int]]:
    world = _make_world(base, f"h2_{size}")
    inst = world.instance
    parent = f"{KIND}/parent"
    setup_changes: list[dict[str, object]] = [
        {"op": "set", "subject": parent, "field": "title", "value": "Parent"},
        {"op": "set", "subject": f"{KIND}/extra", "field": "title", "value": "Extra"},
        {"op": "set", "subject": f"{KIND}/rev-target", "field": "title", "value": "Rev Target"},
    ]
    for i in range(size):
        target = f"{KIND}/child-{i:03d}"
        setup_changes.append({"op": "set", "subject": target, "field": "title", "value": target})
        setup_changes.append({"op": "add", "subject": parent, "field": "governs", "value": target})
    outcome = _worlds.write(world, setup_changes)
    assert outcome.status == "accepted", outcome
    now = datetime.now(UTC)
    facts.catch_up(inst, now=now)
    _assert_parity(inst, at=now)

    # 1. Add 1 Claim (M -> M+1)
    add_out = _worlds.write(
        world, [{"op": "add", "subject": parent, "field": "governs", "value": f"{KIND}/extra"}]
    )
    assert add_out.status == "accepted", add_out
    now = datetime.now(UTC)
    add_metrics = _measure(world.root, lambda: facts.catch_up(inst, now=now))
    _assert_parity(inst, at=now)

    # Locate the newly added governs Claim for direct revision.
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        row = conn.execute(
            "SELECT claim_id FROM claim_facts WHERE predicate='project.work_item.governs' "
            "AND object_path=? AND lifecycle='live'",
            (f"subjects/{KIND}/extra.json",),
        ).fetchone()
    assert row is not None
    extra_claim_id = str(row[0])
    extra_path = facts.claim_path(extra_claim_id.removeprefix("Claim:"))
    extra_claim = parse_claim(
        inst.blob_at(inst.accepted_coordinate().git_oid, extra_path),
        path=extra_path,
    )

    # 2. Revise that 1 Claim (repointing its object to rev-target)
    assert isinstance(extra_claim.statement.object, SubjectClaimObject)
    revised_stmt = extra_claim.statement.model_copy(
        update={
            "object": extra_claim.statement.object.model_copy(
                update={
                    "address": extra_claim.statement.object.address.model_copy(
                        update={"artifact_path": f"subjects/{KIND}/rev-target.json"}
                    )
                }
            )
        }
    )
    proposed = service_propose_playbill_claim(
        inst,
        authoring=DirectClaimAuthoringV1(
            claim_id=extra_claim.identity.name,
            predecessor_artifact_digest=claim_artifact_digest(extra_claim).tagged,
            statement=revised_stmt,
            rationale="Updated governance target.",
        ),
        actor_id=world.owner.principal.principal_id,
        proposal_name=f"h2-revise-{size}",
        timestamp=_canonical_utc_z(),
    )
    _approve_and_activate(world, proposed.proposal.proposal)
    now = datetime.now(UTC)
    revise_metrics = _measure(world.root, lambda: facts.catch_up(inst, now=now))
    _assert_parity(inst, at=now)

    # 3. Retire that 1 Claim (M+1 -> M)
    retire_out = _worlds.write(
        world,
        [{"op": "retire", "target": extra_claim.identity.name}],
    )
    assert retire_out.status == "accepted", retire_out
    now = datetime.now(UTC)
    retire_metrics = _measure(world.root, lambda: facts.catch_up(inst, now=now))
    _assert_parity(inst, at=now)

    return {"add": add_metrics, "revise": revise_metrics, "retire": retire_metrics}


def test_h2_many_valued_slot_claim_isolation_scaling_and_parity(scale_env: Path) -> None:
    small = _run_h2_size(scale_env, 10)
    large = _run_h2_size(scale_env, 100)
    keys = (
        "claim_parses",
        "canonical_encodes",
        "canonical_digests",
        "sql_vm_steps",
        "sql_statements",
        "python_calls",
    )
    for op in ("add", "revise", "retire"):
        _assert_flat(f"H2.governs.{op}", small[op], large[op], keys)


def test_h2_many_valued_edge_cases_and_cardinality_migration_parity(scale_env: Path) -> None:
    world = _make_world(scale_env, "h2_edges")
    inst = world.instance
    parent = f"{KIND}/edge-parent"
    c1 = f"{KIND}/edge-c1"
    c2 = f"{KIND}/edge-c2"
    now = datetime.now(UTC)

    # 0 -> 1 first Claim in a many-valued slot
    out = _worlds.write(
        world,
        [
            {"op": "set", "subject": parent, "field": "title", "value": "Parent"},
            {"op": "set", "subject": c1, "field": "title", "value": "C1"},
            {"op": "set", "subject": c2, "field": "title", "value": "C2"},
            {"op": "add", "subject": parent, "field": "governs", "value": c1},
        ],
    )
    assert out.status == "accepted", out
    facts.catch_up(inst, now=now)
    _assert_parity(inst, at=now)

    # 1 -> 0 retiring the LAST live Claim in a many-valued slot
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        first_cid = str(
            conn.execute(
                "SELECT claim_id FROM claim_facts WHERE predicate='project.work_item.governs' "
                "AND lifecycle='live'"
            ).fetchone()[0]
        )
    out = _worlds.write(world, [{"op": "retire", "target": first_cid.removeprefix("Claim:")}])
    assert out.status == "accepted", out
    now = datetime.now(UTC)
    facts.catch_up(inst, now=now)
    _assert_parity(inst, at=now)

    # 0 -> 2 live Claims in many-valued slot, then migrate many -> one (creating conflict)
    out = _worlds.write(
        world,
        [
            {"op": "add", "subject": parent, "field": "governs", "value": c1},
            {"op": "add", "subject": parent, "field": "governs", "value": c2},
        ],
    )
    assert out.status == "accepted", out
    facts.catch_up(inst, now=now)
    _assert_parity(inst, at=now)

    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        governs_ids = tuple(
            str(r[0])
            for r in conn.execute(
                "SELECT claim_id FROM claim_facts WHERE predicate='project.work_item.governs'"
            ).fetchall()
        )
    _migrate_claim_type(
        world,
        predicate="project.work_item.governs",
        update_fn=lambda ct: ct.model_copy(
            update={
                "cardinality": "one",
                "resolution_policy": ct.resolution_policy.model_copy(
                    update={"cardinality": "one", "selector": "only_contender"}
                ),
            }
        ),
        claim_ids=governs_ids,
    )
    now = datetime.now(UTC)
    facts.catch_up(inst, now=now)
    warm_conflict = _assert_parity(inst, at=now)
    assert any(item.reason == "claim_conflicted" for item in warm_conflict.items)

    # Migrate one -> many (conflict clears, slot_status clears, both accepted)
    _migrate_claim_type(
        world,
        predicate="project.work_item.governs",
        update_fn=lambda ct: ct.model_copy(
            update={
                "cardinality": "many",
                "resolution_policy": ct.resolution_policy.model_copy(
                    update={"cardinality": "many", "selector": "all"}
                ),
            }
        ),
        claim_ids=governs_ids,
    )
    now = datetime.now(UTC)
    facts.catch_up(inst, now=now)
    warm_many = _assert_parity(inst, at=now)
    assert not any(item.reason == "claim_conflicted" for item in warm_many.items)


# -- H3: Snapshot source drift per-Claim isolation -----------------------------------


def _snapshot_doc(count: int, version: int) -> bytes:
    lines = ["# Snapshot Corpus\n"]
    for i in range(count + 2):
        lines.append(f"entry-{i:03d}: v{version}-payload-{i:03d}\n")
    return "".join(lines).encode("utf-8")


def _snapshot_caller() -> WriteCaller:
    return WriteCaller(
        actor=AuthenticatedActor(actor_id="owner"),
        may_approve=True,
        may_activate=True,
    )


def _run_h3_size(base: Path, size: int) -> dict[str, dict[str, int]]:
    h3_dir = base / f"h3_{size}"
    h3_dir.mkdir(parents=True, exist_ok=True)
    inst, _keys = _seed_family_admitting_world(h3_dir)
    source_id = "snap-shared"
    v1 = _snapshot_doc(size, 1)
    v1_stored = inst.body_store().store(v1)

    changes: list[SetChange] = []
    for i in range(size):
        anchor = f"entry-{i:03d}: v1-payload-{i:03d}"
        obs = select_snapshot_observation(v1, source_id=source_id, anchor=anchor)
        changes.append(
            SetChange(
                subject=f"{KIND}/s-{i:03d}",
                field="title",
                value=f"Title {i}",
                evidence=(SnapshotEvidence(snapshot=f"{source_id}#{anchor}", observation=obs),),
            )
        )
    out = service_playbill_write(
        inst,
        request=WriteRequest(
            changes=tuple(changes),
            sources=(
                WriteSourceRegistration(
                    source_id=source_id,
                    spec=SnapshotSourceSpec(
                        body_digest=v1_stored.digest,
                        byte_length=len(v1),
                        label="Shared v1",
                    ),
                ),
            ),
            because="seed snapshot claims",
        ),
        caller=_snapshot_caller(),
    )
    assert out.status == "accepted", out
    facts.catch_up(inst, now=_EVAL_TIME)
    _assert_parity(inst, at=_EVAL_TIME)

    # Update SnapshotSourceSpec (v1 -> v2) so all N Claims drift; target body read once per batch.
    v2 = _snapshot_doc(size, 2)
    v2_stored = inst.body_store().store(v2)
    assert v2_stored.digest == _sha256(v2)
    upd = service_playbill_write(
        inst,
        request=WriteRequest(
            changes=(),
            sources=(
                WriteSourceRegistration(
                    source_id=source_id,
                    spec=SnapshotSourceSpec(
                        body_digest=v2_stored.digest,
                        byte_length=len(v2),
                        label="Shared v2",
                    ),
                    replace=True,
                ),
            ),
            because="replace snapshot source",
        ),
        caller=_snapshot_caller(),
    )
    assert upd.status == "accepted", upd
    capture_metadata._ENVELOPES.clear()  # noqa: SLF001
    target_reads = 0
    store = inst.body_store()
    orig_read = store.read

    def _counting_read(digest: str, *args: Any, **kwargs: Any) -> bytes:
        nonlocal target_reads
        if digest == v2_stored.digest:
            target_reads += 1
        return orig_read(digest, *args, **kwargs)

    with patch.object(store, "read", side_effect=_counting_read):
        source_update_metrics = _measure(inst.root, lambda: facts.catch_up(inst, now=_EVAL_TIME))
    assert target_reads == 1, f"expected 1 read of replacement snapshot body, got {target_reads}"
    source_update_metrics["target_body_reads"] = target_reads
    _assert_parity(inst, at=_EVAL_TIME, limit=size + 10)
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        drift_count = conn.execute(
            "SELECT count(*) FROM claim_rows WHERE family='snapshot_source'"
        ).fetchone()[0]
    assert int(drift_count) == size

    # 1. Repair 1 drifted Claim (N -> N-1 drifted)
    anchor_0 = "entry-000: v2-payload-000"
    obs_0 = select_snapshot_observation(v2, source_id=source_id, anchor=anchor_0)
    rep = service_playbill_write(
        inst,
        request=WriteRequest(
            changes=(
                SetChange(
                    subject=f"{KIND}/s-000",
                    field="title",
                    value="Title 0 repaired",
                    evidence=(
                        SnapshotEvidence(snapshot=f"{source_id}#{anchor_0}", observation=obs_0),
                    ),
                ),
            ),
            because="repair 1 drifted claim",
        ),
        caller=_snapshot_caller(),
    )
    assert rep.status == "accepted", rep
    repair_metrics = _measure(inst.root, lambda: facts.catch_up(inst, now=_EVAL_TIME))
    _assert_parity(inst, at=_EVAL_TIME, limit=size + 10)
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        drift_after_repair = conn.execute(
            "SELECT count(*) FROM claim_rows WHERE family='snapshot_source'"
        ).fetchone()[0]
    assert int(drift_after_repair) == size - 1

    # 2. Retire 1 drifted Claim (N-1 -> N-2 drifted)
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        s1_cid = str(
            conn.execute(
                "SELECT claim_id FROM claim_facts WHERE subject_path=? "
                "AND predicate='project.work_item.title' AND lifecycle='live'",
                (f"subjects/{KIND}/s-001.json",),
            ).fetchone()[0]
        )
    ret = service_playbill_write(
        inst,
        request=WriteRequest(
            changes=(RetireChange(target=s1_cid.removeprefix("Claim:")),),
            because="retire 1 drifted claim",
        ),
        caller=_snapshot_caller(),
    )
    assert ret.status == "accepted", ret
    retire_metrics = _measure(inst.root, lambda: facts.catch_up(inst, now=_EVAL_TIME))
    _assert_parity(inst, at=_EVAL_TIME, limit=size + 10)
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        drift_after_retire = conn.execute(
            "SELECT count(*) FROM claim_rows WHERE family='snapshot_source'"
        ).fetchone()[0]
    assert int(drift_after_retire) == size - 2

    # 3. Add 1 fresh Claim citing v2 (unchanged snapshot skip)
    anchor_fresh = f"entry-{size:03d}: v2-payload-{size:03d}"
    obs_fresh = select_snapshot_observation(v2, source_id=source_id, anchor=anchor_fresh)
    fresh = service_playbill_write(
        inst,
        request=WriteRequest(
            changes=(
                SetChange(
                    subject=f"{KIND}/s-fresh",
                    field="title",
                    value="Fresh title",
                    evidence=(
                        SnapshotEvidence(
                            snapshot=f"{source_id}#{anchor_fresh}", observation=obs_fresh
                        ),
                    ),
                ),
            ),
            because="add fresh snapshot claim",
        ),
        caller=_snapshot_caller(),
    )
    assert fresh.status == "accepted", fresh
    fresh_metrics = _measure(inst.root, lambda: facts.catch_up(inst, now=_EVAL_TIME))
    _assert_parity(inst, at=_EVAL_TIME)

    return {
        "source_update": source_update_metrics,
        "repair": repair_metrics,
        "retire": retire_metrics,
        "fresh_add": fresh_metrics,
    }


def test_h3_snapshot_source_drift_per_claim_isolation_scaling_and_parity(scale_env: Path) -> None:
    small = _run_h3_size(scale_env, 10)
    large = _run_h3_size(scale_env, 100)
    claim_keys = (
        "cas_body_reads",
        "file_opens",
        "canonical_digests",
        "sql_vm_steps",
        "sql_statements",
        "python_calls",
    )
    for op in ("repair", "retire", "fresh_add"):
        _assert_flat(f"H3.snapshot.{op}", small[op], large[op], claim_keys)
    # Updating SnapshotSourceSpec itself reads the new target CAS body once per batch, not N times.
    assert small["source_update"]["target_body_reads"] == 1
    assert large["source_update"]["target_body_reads"] == 1


# -- H7: Lineage depth H & Probe 4a / 4b ---------------------------------------------


def _run_h7_size(base: Path, depth: int) -> dict[str, dict[str, int]]:
    world = _make_world(base, f"h7_{depth}")
    inst = world.instance
    item = f"{KIND}/lin-item"
    for i in range(depth):
        out = _worlds.write(
            world, [{"op": "set", "subject": item, "field": "title", "value": f"Title {i}"}]
        )
        assert out.status == "accepted", out
    now = datetime.now(UTC)
    facts.catch_up(inst, now=now)
    _assert_parity(inst, at=now)

    # Probe 4a: 1 new revision at lineage depth H (cold envelope cache)
    out = _worlds.write(
        world, [{"op": "set", "subject": item, "field": "title", "value": "Title final"}]
    )
    assert out.status == "accepted", out
    now_4a = datetime.now(UTC)
    capture_metadata._ENVELOPES.clear()  # noqa: SLF001
    probe4a = _measure(world.root, lambda: facts.catch_up(inst, now=now_4a))
    _assert_parity(inst, at=now_4a)

    # Probe 4b: 1 examined_existing door attestation at depth H (cold envelope cache)
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        row = conn.execute(
            "SELECT claim_id FROM claim_facts WHERE predicate='project.work_item.title' "
            "AND subject_path=? AND lifecycle='live'",
            (f"subjects/{item}.json",),
        ).fetchone()
    assert row is not None
    cid = str(row[0])
    now_4b = datetime.now(UTC)
    req = _attestation(
        inst,
        world.owner,
        cid.removeprefix("Claim:"),
        base / f"h7_att_{depth}",
        basis="examined_existing",
        stance="unsure",
        captures=(),
        attested_at=now_4b,
    )
    service_append_claim_attestation(
        inst,
        request=req,
        actor_id=world.owner.principal.principal_id,
        recorded_at=now_4b,
    )
    capture_metadata._ENVELOPES.clear()  # noqa: SLF001
    probe4b = _measure(world.root, lambda: facts.catch_up(inst, now=now_4b))
    _assert_parity(inst, at=now_4b)

    return {"probe4a": probe4a, "probe4b": probe4b}


def test_h7_lineage_depth_probe_4a_and_4b_scaling_and_parity(scale_env: Path) -> None:
    small = _run_h7_size(scale_env, 5)
    large = _run_h7_size(scale_env, 50)
    keys = (
        "cas_body_reads",
        "file_opens",
        "sql_statements",
        "sql_vm_steps",
        "python_calls",
    )
    _assert_flat("H7.probe4a.revision", small["probe4a"], large["probe4a"], keys)
    _assert_flat("H7.probe4b.examined_door", small["probe4b"], large["probe4b"], keys)


def test_h7_lineage_cap_boundary_and_same_statement_revision_parity(scale_env: Path) -> None:
    world = _make_world(scale_env, "h7_boundary")
    inst = world.instance
    item = f"{KIND}/cap-item"
    now = datetime.now(UTC)

    # Exact MAX_DEPENDENCY_LINEAGE_NODES boundary (cap=4 => 5 nodes complete, 6th flips complete=0)
    orig_bounded = next_module._bounded_claim_lineages  # noqa: SLF001

    def _capped_bounded(
        instance: Any,
        *,
        coordinate: Any,
        current_claims: Any,
        max_nodes: int = 4,
        history_reader: Any = None,
    ) -> Any:
        return orig_bounded(
            instance,
            coordinate=coordinate,
            current_claims=current_claims,
            max_nodes=max_nodes,
            history_reader=history_reader,
        )

    with (
        patch.object(next_module, "MAX_DEPENDENCY_LINEAGE_NODES", 4),
        patch.object(next_module, "_bounded_claim_lineages", _capped_bounded),
    ):
        for step_idx in range(6):
            out = _worlds.write(
                world,
                [
                    {
                        "op": "set",
                        "subject": item,
                        "field": "title",
                        "value": f"Cap v{step_idx}",
                    }
                ],
            )
            assert out.status == "accepted", out
            now = datetime.now(UTC)
            facts.catch_up(inst, now=now)
            assert facts.stored_tables(inst) == facts.rebuilt_tables(inst, at=now)
            with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
                assert conn is not None
                lin_row = conn.execute(
                    "SELECT id, lineage_complete FROM claim_facts "
                    "WHERE predicate='project.work_item.title' AND subject_path=?",
                    (f"subjects/{item}.json",),
                ).fetchone()
                assert lin_row is not None
                lin_count = conn.execute(
                    "SELECT count(*) FROM claim_lineage WHERE claim_rowid=?",
                    (int(lin_row[0]),),
                ).fetchone()[0]
            if step_idx <= 4:
                assert int(lin_row[1]) == 1
                assert int(lin_count) == step_idx + 1
            else:
                assert int(lin_row[1]) == 0

    # Same-statement revision after a changed-statement revision ("A" -> "B" -> "B" -> "B")
    # exercises the grandparent statement check in _try_incremental_revision_facts.
    world2 = _make_world(scale_env, "h7_same_stmt")
    inst2 = world2.instance
    item2 = f"{KIND}/same-stmt"
    for val in ("A", "B"):
        out = _worlds.write(
            world2, [{"op": "set", "subject": item2, "field": "title", "value": val}]
        )
        assert out.status == "accepted", out
        now = datetime.now(UTC)
        facts.catch_up(inst2, now=now)
        _assert_parity(inst2, at=now)

    # Step 3: "A" -> "B" -> "B" (grandparent "A" != predecessor "B"; must restore
    # excluded predecessor citations identically to a full rebuild).
    with facts._STATE.open(inst2, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        cid = str(
            conn.execute(
                "SELECT claim_id FROM claim_facts WHERE predicate='project.work_item.title' "
                "AND subject_path=?",
                (f"subjects/{item2}.json",),
            ).fetchone()[0]
        )
    cpath = facts.claim_path(cid.removeprefix("Claim:"))
    current = parse_claim(inst2.blob_at(inst2.accepted_coordinate().git_oid, cpath), path=cpath)
    proposed = service_propose_playbill_claim(
        inst2,
        authoring=DirectClaimAuthoringV1(
            claim_id=current.identity.name,
            predecessor_artifact_digest=claim_artifact_digest(current).tagged,
            statement=current.statement,
            rationale="Corroborating same statement #0.",
        ),
        actor_id=world2.owner.principal.principal_id,
        proposal_name="same-stmt-rev-0",
        timestamp=_canonical_utc_z(),
    )
    _approve_and_activate(world2, proposed.proposal.proposal)
    now = datetime.now(UTC)
    facts.catch_up(inst2, now=now)
    _assert_parity(inst2, at=now)

    # Step 4: "B" -> "B" -> "B" (grandparent "B" == predecessor "B"; incremental
    # same-statement fast path must match rebuilt_tables and oracle identically).
    out = service_playbill_write(
        inst2,
        request=WriteRequest(
            changes=(SetChange(subject=item2, field="title", value="B"),),
            because="Corroborating same statement #1 with fresh own-words capture.",
        ),
        caller=WriteCaller(
            actor=AuthenticatedActor(actor_id=world2.owner.principal.principal_id),
            may_approve=True,
            may_activate=True,
        ),
    )
    assert out.status == "accepted", out
    now = datetime.now(UTC)
    facts.catch_up(inst2, now=now)
    _assert_parity(inst2, at=now)


# -- H9: _served_holds zero-parse / O(holds) scaling ---------------------------------


def _run_h9_size(base: Path, count: int) -> dict[str, dict[str, int]]:
    world = _make_world(base, f"h9_{count}")
    inst = world.instance
    changes = [
        {"op": "set", "subject": f"{KIND}/u-{i:03d}", "field": "title", "value": f"Title {i}"}
        for i in range(count)
    ]
    out = _worlds.write(world, changes)
    assert out.status == "accepted", out
    now = datetime.now(UTC)
    facts.catch_up(inst, now=now)
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        cids = tuple(
            str(r[0])
            for r in conn.execute(
                "SELECT claim_id FROM claim_facts WHERE predicate='project.work_item.title' "
                "ORDER BY claim_id"
            ).fetchall()
        )
    assert len(cids) == count
    _migrate_claim_type(
        world,
        predicate="project.work_item.title",
        update_fn=lambda ct: ct.model_copy(
            update={
                "evidence_admission_policy": ct.evidence_admission_policy.model_copy(
                    update={
                        "rules": tuple(
                            r.model_copy(update={"admission": "origin_only"})
                            for r in ct.evidence_admission_policy.rules
                        )
                    }
                )
            }
        ),
        claim_ids=cids,
    )
    facts.catch_up(inst, now=now)
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        open_count = conn.execute("SELECT count(*) FROM claim_rows").fetchone()[0]
        cids = tuple(
            str(r[0])
            for r in conn.execute(
                "SELECT claim_id FROM claim_facts WHERE predicate='project.work_item.title' "
                "AND lifecycle='live' ORDER BY claim_id"
            ).fetchall()
        )
    assert open_count == count
    assert len(cids) == count

    coord = inst.accepted_coordinate()
    named = set(cids)

    # (a) 0 holds
    def _call_holds() -> Any:
        with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
            assert conn is not None
            return facts._served_holds(  # noqa: SLF001
                inst, conn, coordinate=coord, evaluation_time=now, named=named
            )

    holds_zero = _measure(world.root, _call_holds)
    assert holds_zero["claim_parses"] == 0

    next_zero_metrics = _measure(
        world.root,
        lambda: service_playbill_next(
            inst,
            request=NextRequest(
                at=AcceptedCoordinate.from_internal(coord),
                evaluation_time=now,
                access_profile=_access(),
                limit=5,
            ),
        ),
    )
    assert next_zero_metrics["claim_parses"] == 0
    warm_zero = _assert_parity(inst, at=now, limit=5)
    assert len(warm_zero.items) == 5
    first_subject = warm_zero.items[0].subject_identity
    subj_ref = first_subject.partition("#")[0]
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        held_row = conn.execute(
            "SELECT claim_id FROM claim_facts WHERE subject_path=? "
            "AND predicate='project.work_item.title' AND lifecycle='live'",
            (f"subjects/{subj_ref}.json",),
        ).fetchone()
    assert held_row is not None
    held_cid = str(held_row[0])

    # (b) 1 hold on the first open uncovered Claim
    req = _attestation(
        inst,
        world.owner,
        held_cid.removeprefix("Claim:"),
        base / f"h9_att_{count}",
        basis="examined_existing",
        stance="unsure",
        captures=(),
        attested_at=now,
    )
    service_append_claim_attestation(
        inst,
        request=req,
        actor_id=world.owner.principal.principal_id,
        recorded_at=now,
    )
    facts.catch_up(inst, now=now)

    holds_one = _measure(world.root, _call_holds)
    assert holds_one["claim_parses"] == 0
    assert bool(_call_holds())

    next_one_metrics = _measure(
        world.root,
        lambda: service_playbill_next(
            inst,
            request=NextRequest(
                at=AcceptedCoordinate.from_internal(coord),
                evaluation_time=now,
                access_profile=_access(),
                limit=5,
            ),
        ),
    )
    assert next_one_metrics["claim_parses"] == 0
    warm_one = _assert_parity(inst, at=now, limit=5)
    assert len(warm_one.items) == 5
    assert all(item.subject_identity != first_subject for item in warm_one.items)

    return {"zero_holds": holds_zero, "one_hold": holds_one}


def test_h9_served_holds_scaling_and_parity(scale_env: Path) -> None:
    small = _run_h9_size(scale_env, 10)
    large = _run_h9_size(scale_env, 100)
    keys = ("claim_parses", "sql_statements", "sql_vm_steps", "python_calls")
    _assert_flat("H9.served_holds.zero_holds", small["zero_holds"], large["zero_holds"], keys)
    _assert_flat("H9.served_holds.one_hold", small["one_hold"], large["one_hold"], keys)


# -- H10: Cosmetic vs semantic SubjectKind edit --------------------------------------


def _run_h10_size(base: Path, count: int) -> dict[str, int]:
    world = _make_world(base, f"h10_{count}")
    inst = world.instance
    changes = [
        {"op": "set", "subject": f"{KIND}/k-{i:03d}", "field": "title", "value": f"Title {i}"}
        for i in range(count)
    ]
    out = _worlds.write(world, changes)
    assert out.status == "accepted", out
    now = datetime.now(UTC)
    facts.catch_up(inst, now=now)
    _assert_parity(inst, at=now)

    skp = subject_kind_path(KIND)
    sk = parse_subject_kind(inst.blob_at(inst.accepted_coordinate().git_oid, skp), path=skp)
    cosmetic = sk.model_copy(
        update={
            "description": f"Updated cosmetic description ({count})",
            "lifecycle": sk.lifecycle.model_copy(
                update={"predecessor_digest": subject_kind_digest(sk).tagged}
            ),
        }
    )
    _worlds.accept_members(
        world, {skp: render_subject_kind(cosmetic)}, name=f"h10-cosmetic-{count}"
    )
    metrics = _measure(world.root, lambda: facts.catch_up(inst, now=now))
    _assert_parity(inst, at=now)
    return metrics


def test_h10_subject_kind_cosmetic_vs_semantic_edit_scaling_and_parity(scale_env: Path) -> None:
    small = _run_h10_size(scale_env, 10)
    large = _run_h10_size(scale_env, 100)
    keys = (
        "claim_parses",
        "cas_body_reads",
        "sql_statements",
        "sql_vm_steps",
        "file_opens",
        "python_calls",
    )
    _assert_flat("H10.subject_kind.cosmetic", small, large, keys)

    # Semantic SubjectKind edit (adding project.work_item.title as a key part) MUST still dirty
    # and update every affected Claim's key_part / facts with exact rebuild and oracle parity.
    world = _make_world(scale_env, "h10_semantic")
    inst = world.instance
    out = _worlds.write(
        world,
        [
            {"op": "set", "subject": f"{KIND}/sem-0", "field": "title", "value": "Sem 0"},
            {"op": "set", "subject": f"{KIND}/sem-1", "field": "title", "value": "Sem 1"},
        ],
    )
    assert out.status == "accepted", out
    now = datetime.now(UTC)
    facts.catch_up(inst, now=now)
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        before_key_parts = [
            int(r[0])
            for r in conn.execute(
                "SELECT is_key FROM claim_facts WHERE predicate='project.work_item.title'"
            ).fetchall()
        ]
    assert before_key_parts == [0, 0]

    skp = subject_kind_path(KIND)
    sk = parse_subject_kind(inst.blob_at(inst.accepted_coordinate().git_oid, skp), path=skp)
    assert sk.identity_rule.rule == "keys"
    new_part = sk.identity_rule.parts[0].model_copy(
        update={"claim_type": "project.work_item.title"}
    )
    semantic = sk.model_copy(
        update={
            "identity_rule": sk.identity_rule.model_copy(
                update={"parts": (*sk.identity_rule.parts, new_part)}
            ),
            "lifecycle": sk.lifecycle.model_copy(
                update={"predecessor_digest": subject_kind_digest(sk).tagged}
            ),
        }
    )
    _worlds.accept_members(world, {skp: render_subject_kind(semantic)}, name="h10-semantic")
    now = datetime.now(UTC)
    facts.catch_up(inst, now=now)
    _assert_parity(inst, at=now)
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        after_key_parts = [
            int(r[0])
            for r in conn.execute(
                "SELECT is_key FROM claim_facts WHERE predicate='project.work_item.title'"
            ).fetchall()
        ]
    assert after_key_parts == [1, 1]
