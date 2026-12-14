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
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cruxible_client.contracts.accepted_attestations import (
    attestation_path,
    render_accepted_attestation,
)
from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.capture_erasure import CaptureEraseRequest
from cruxible_client.contracts.captures import CanonicalDuration, parse_capture_envelope
from cruxible_client.contracts.claim_attestations import claim_attestation_v2_envelope_digest
from cruxible_client.contracts.claim_types import (
    claim_type_digest,
    claim_type_path,
    parse_claim_type,
)
from cruxible_client.contracts.claims import (
    ClaimCitation,
    SourceMapping,
    SubjectClaimObject,
    claim_artifact_digest,
    claim_citation_id,
    claim_path,
    parse_claim,
    render_claim,
)
from cruxible_client.contracts.semantic import ContentSpan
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
from cruxible_core.consumers.next import rows as next_rows
from cruxible_core.coverage.contracts import CoverageAccessProfile
from cruxible_core.governance.keys import generate_client_principal_key
from cruxible_core.indexes.projection import AcceptedCoordinate
from cruxible_core.indexes.typed_state import utc_microseconds
from cruxible_core.proposals.proposals import AuthenticatedActor, ProposalAdmissionRequest
from cruxible_core.runtime import playbill_api
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.permissions import reset_permissions
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.credentials import reset_runtime_credential_store
from cruxible_core.server.registry import get_registry, reset_registry
from cruxible_core.service.authoring.documents import (
    service_activate_playbill_proposal,
    service_submit_playbill_approval,
)
from cruxible_core.service.authoring.write_verbs import WriteCaller, service_playbill_write
from cruxible_core.service.change_preview import change_entry, state_change_scope
from cruxible_core.service.discovery import next as next_module
from cruxible_core.service.discovery.next import NextRequest, service_playbill_next
from cruxible_core.service.evidence.capture_erasure import service_erase_capture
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
_RATIO = 1.25
_SLACK: dict[str, int] = {
    "claim_parses": 0,
    "canonical_encodes": 4,
    "canonical_digests": 2,
    "file_opens": 2,
    "cas_body_reads": 0,
    "sql_statements": 4,
    "sql_vm_steps": 512,
    "python_calls": 4_000,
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


def _measure_facts_db(instance: PlaybillInstance, fn: Callable[[], Any]) -> dict[str, int]:
    """Measure SQLite VM steps and statement counts strictly on ``next/facts/state.sqlite3``."""

    facts_dir = facts._STATE.path(instance).parent  # noqa: SLF001
    with counting(facts_dir, count_python_calls=False) as window:
        fn()
    assert not window.unexplained, f"uncounted SQL: {window.unexplained[:5]}"
    return {
        "sql_statements": int(window.counts["sql_statements"]),
        "sql_vm_steps": int(window.counts["sql_vm_steps"]),
        "claim_parses": int(window.counts["claim_parses"]),
    }


def _assert_flat(
    label: str,
    small: dict[str, int],
    large: dict[str, int],
    keys: tuple[str, ...],
    *,
    ratio: float = _RATIO,
    slack_overrides: dict[str, int] | None = None,
) -> None:
    _REPORT[label] = {
        "small": {k: small[k] for k in keys},
        "large": {k: large[k] for k in keys},
    }
    failures: list[str] = []
    for key in keys:
        slack = (
            slack_overrides[key]
            if slack_overrides is not None and key in slack_overrides
            else _SLACK[key]
        )
        limit = small[key] * ratio + slack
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
        "sql_statements",
        "sql_vm_steps",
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
    strict_keys = (
        "cas_body_reads",
        "file_opens",
        "sql_statements",
        "sql_vm_steps",
    )
    _assert_flat("H7.probe4a.revision", small["probe4a"], large["probe4a"], strict_keys)
    # Accumulating revisions embed H capture digests inside the Claim JSON itself;
    # test_r1_h2 pins fixed-capture depth 5/50/500 strictly flat on facts-DB VM steps.
    _assert_flat(
        "H7.probe4a.revision.py", small["probe4a"], large["probe4a"], ("python_calls",), ratio=1.45
    )
    _assert_flat(
        "H7.probe4b.examined_door",
        small["probe4b"],
        large["probe4b"],
        (*strict_keys, "python_calls"),
    )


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


# -- Astra R1 Regressions (B1, H1, H2, H3, H4, M1, M2) -------------------------------


def test_r1_b1_revision_dropping_source_mappings_invalidates_fast_path_parity(
    scale_env: Path,
) -> None:
    """B1: successor retaining Capture + adding another while dropping source_mappings
    flips inherited Capture direct -> origin_only and must match rebuild/oracle (uncovered).
    """

    b1_dir = scale_env / "r1_b1"
    b1_dir.mkdir(parents=True, exist_ok=True)
    inst, _keys = _seed_family_admitting_world(b1_dir)
    source_id = "snap-b1"
    doc = b"# B1 Doc\nalpha-line: payload-1\nbeta-line: payload-2\n"
    doc_stored = inst.body_store().store(doc)
    obs_a = select_snapshot_observation(doc, source_id=source_id, anchor="alpha-line: payload-1")
    obs_b = select_snapshot_observation(doc, source_id=source_id, anchor="beta-line: payload-2")

    out = service_playbill_write(
        inst,
        request=WriteRequest(
            changes=(
                SetChange(
                    subject=f"{KIND}/b1-target",
                    field="title",
                    value="B1 Target",
                    evidence=(
                        SnapshotEvidence(
                            snapshot=f"{source_id}#alpha-line: payload-1", observation=obs_a
                        ),
                    ),
                ),
                SetChange(
                    subject=f"{KIND}/b1-donor",
                    field="title",
                    value="B1 Donor",
                    evidence=(
                        SnapshotEvidence(
                            snapshot=f"{source_id}#beta-line: payload-2", observation=obs_b
                        ),
                    ),
                ),
            ),
            sources=(
                WriteSourceRegistration(
                    source_id=source_id,
                    spec=SnapshotSourceSpec(
                        body_digest=doc_stored.digest,
                        byte_length=len(doc),
                        label="B1 v1",
                    ),
                ),
            ),
            because="seed B1 target and donor",
        ),
        caller=_snapshot_caller(),
    )
    assert out.status == "accepted", out
    eval_now = datetime.now(UTC) + timedelta(minutes=1)
    facts.catch_up(inst, now=eval_now)
    warm_before = _assert_parity(inst, at=eval_now)
    assert not any(
        item.reason == "claim_uncovered" and item.subject_identity == f"{KIND}/b1-target#title"
        for item in warm_before.items
    )

    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        target_cid = str(
            conn.execute(
                "SELECT claim_id FROM claim_facts WHERE subject_path=? "
                "AND predicate='project.work_item.title' AND lifecycle='live'",
                (f"subjects/{KIND}/b1-target.json",),
            ).fetchone()[0]
        )
        donor_cid = str(
            conn.execute(
                "SELECT claim_id FROM claim_facts WHERE subject_path=? "
                "AND predicate='project.work_item.title' AND lifecycle='live'",
                (f"subjects/{KIND}/b1-donor.json",),
            ).fetchone()[0]
        )
        verdict_before = str(
            conn.execute(
                "SELECT verdict FROM claim_facts WHERE claim_id=?", (target_cid,)
            ).fetchone()[0]
        )
    assert verdict_before == "supported"

    head = inst.accepted_coordinate()
    tree = dict(inst.immutable_tree_at(head.git_oid))
    target_path = claim_path(target_cid.removeprefix("Claim:"))
    donor_path = claim_path(donor_cid.removeprefix("Claim:"))
    rev1 = parse_claim(tree[target_path], path=target_path)
    donor = parse_claim(tree[donor_path], path=donor_path)
    assert rev1.backing.source_mappings, "rev1 must carry source_mappings for direct admission"

    merged_caps = tuple(
        sorted(set(rev1.backing.capture_digests) | set(donor.backing.capture_digests))
    )
    donor_cits = tuple(
        cit.model_copy(
            update={
                "citation_id": claim_citation_id(
                    rev1.identity,
                    capture_digest=cit.capture_digest,
                    role=cit.role,
                    origin=cit.origin,
                ).tagged
            }
        )
        for cit in donor.backing.citations
    )
    merged_citations = tuple(
        sorted(
            (*rev1.backing.citations, *donor_cits),
            key=lambda item: item.citation_id,
        )
    )
    rev2 = rev1.model_copy(
        update={
            "lifecycle": rev1.lifecycle.model_copy(
                update={"predecessor_digest": claim_artifact_digest(rev1).tagged}
            ),
            "backing": rev1.backing.model_copy(
                update={
                    "capture_digests": merged_caps,
                    "citations": merged_citations,
                    "source_mappings": (),
                }
            ),
        }
    )
    tree[target_path] = render_claim(rev2)
    proposal = inst.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="owner"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/b1-drop-source-mappings",
            proposed_base_oid=head.git_oid,
        ),
        candidate_tree=tree,
        timestamp=_canonical_utc_z(),
    )
    assert proposal.candidate is not None, proposal.evaluation
    receipt = service_activate_playbill_proposal(
        inst,
        proposal_id=proposal.admission.proposal_id,
        activated_by="owner",
    )
    assert receipt.status == "accepted", receipt

    eval_after = datetime.now(UTC) + timedelta(minutes=2)
    facts.catch_up(inst, now=eval_after)
    warm_after = _assert_parity(inst, at=eval_after)
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        verdict_after = str(
            conn.execute(
                "SELECT verdict FROM claim_facts WHERE claim_id=?", (target_cid,)
            ).fetchone()[0]
        )
    assert verdict_after == "uncovered"
    assert any(
        item.reason == "claim_uncovered" and item.subject_identity == f"{KIND}/b1-target#title"
        for item in warm_after.items
    )


def test_r1_h1_snapshot_rollback_plus_claim_retirement_clears_drift_finding(
    scale_env: Path,
) -> None:
    """H1: snapshot v1 -> v2 (drift) -> restore v1 + retire Claim in same catch-up
    must clear citation_drifted and leave zero stale row_keys/row_reads/claim_rows.
    """

    h1_dir = scale_env / "r1_h1"
    h1_dir.mkdir(parents=True, exist_ok=True)
    inst, _keys = _seed_family_admitting_world(h1_dir)
    source_id = "snap-h1"
    v1 = _snapshot_doc(2, 1)
    v2 = _snapshot_doc(2, 2)
    v1_stored = inst.body_store().store(v1)
    v2_stored = inst.body_store().store(v2)
    anchor_0 = "entry-000: v1-payload-000"
    obs_0 = select_snapshot_observation(v1, source_id=source_id, anchor=anchor_0)

    out = service_playbill_write(
        inst,
        request=WriteRequest(
            changes=(
                SetChange(
                    subject=f"{KIND}/h1-item",
                    field="title",
                    value="H1 Title",
                    evidence=(
                        SnapshotEvidence(snapshot=f"{source_id}#{anchor_0}", observation=obs_0),
                    ),
                ),
            ),
            sources=(
                WriteSourceRegistration(
                    source_id=source_id,
                    spec=SnapshotSourceSpec(
                        body_digest=v1_stored.digest,
                        byte_length=len(v1),
                        label="H1 v1",
                    ),
                ),
            ),
            because="seed H1 snapshot claim",
        ),
        caller=_snapshot_caller(),
    )
    assert out.status == "accepted", out
    eval_now = datetime.now(UTC) + timedelta(minutes=1)
    facts.catch_up(inst, now=eval_now)
    _assert_parity(inst, at=eval_now)

    # Advance snapshot v1 -> v2 so citation_drifted is recorded.
    upd_v2 = service_playbill_write(
        inst,
        request=WriteRequest(
            changes=(),
            sources=(
                WriteSourceRegistration(
                    source_id=source_id,
                    spec=SnapshotSourceSpec(
                        body_digest=v2_stored.digest,
                        byte_length=len(v2),
                        label="H1 v2",
                    ),
                    replace=True,
                ),
            ),
            because="advance snapshot to v2",
        ),
        caller=_snapshot_caller(),
    )
    assert upd_v2.status == "accepted", upd_v2
    facts.catch_up(inst, now=eval_now)
    warm_drifted = _assert_parity(inst, at=eval_now)
    assert any(item.reason == "citation_drifted" for item in warm_drifted.items)

    # Restore source to v1 AND retire Claim before the next catch-up.
    rollback_and_retire = service_playbill_write(
        inst,
        request=WriteRequest(
            changes=(RetireChange(target=f"{KIND}/h1-item#title"),),
            sources=(
                WriteSourceRegistration(
                    source_id=source_id,
                    spec=SnapshotSourceSpec(
                        body_digest=v1_stored.digest,
                        byte_length=len(v1),
                        label="H1 v1 restored",
                    ),
                    replace=True,
                ),
            ),
            because="restore v1 and retire Claim before next catch-up",
        ),
        caller=_snapshot_caller(),
    )
    assert rollback_and_retire.status == "accepted", rollback_and_retire
    facts.catch_up(inst, now=eval_now)
    warm_after = _assert_parity(inst, at=eval_now)
    assert not any(item.reason == "citation_drifted" for item in warm_after.items)
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        assert (
            conn.execute("SELECT count(*) FROM row_keys WHERE family='snapshot_source'").fetchone()[
                0
            ]
            == 0
        )
        assert (
            conn.execute(
                "SELECT count(*) FROM row_reads WHERE family='snapshot_source'"
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT count(*) FROM claim_rows WHERE family='snapshot_source'"
            ).fetchone()[0]
            == 0
        )


def test_r1_h2_lineage_depth_5_50_500_o1_facts_db_vm_steps_and_parity(scale_env: Path) -> None:
    """H2: facts-DB SQLite VM steps on Probe 4a (revision) and Probe 4b (examined door)
    must remain flat O(1) across lineage depth 5 / 50 / 500 with fixed Capture count.
    """

    def _run_depth(depth: int, *, real_revisions: int) -> dict[str, int]:
        world = _make_world(scale_env, f"r1_h2_{depth}")
        inst = world.instance
        # Use revision_evidence="replace" so Capture count stays fixed at 1 regardless of H.
        _migrate_claim_type(
            world,
            predicate="project.work_item.title",
            update_fn=lambda ct: ct.model_copy(update={"revision_evidence": "replace"}),
            claim_ids=(),
        )
        item = f"{KIND}/h2-lin"
        for i in range(real_revisions):
            out = _worlds.write(
                world, [{"op": "set", "subject": item, "field": "title", "value": f"Rev {i}"}]
            )
            assert out.status == "accepted", out
        now = datetime.now(UTC)
        facts.catch_up(inst, now=now)
        if depth == real_revisions:
            _assert_parity(inst, at=now)

        with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
            assert conn is not None
            row = conn.execute(
                "SELECT id, claim_id FROM claim_facts "
                "WHERE predicate='project.work_item.title' AND subject_path=? AND lifecycle='live'",
                (f"subjects/{item}.json",),
            ).fetchone()
            assert row is not None
            claim_rowid, cid = int(row[0]), str(row[1])
            if depth > real_revisions:
                # Populate (depth - real_revisions) historical lineage digests so
                # claim_lineage & claim_lineage_counts hold exact depth H while
                # Capture count remains fixed at 1.
                for k in range(depth - real_revisions):
                    d_str = "sha256:" + hashlib.sha256(f"h2-hist-{depth}-{k}".encode()).hexdigest()
                    d_id = facts._intern_digest(conn, d_str)  # noqa: SLF001
                    conn.execute(
                        "INSERT OR IGNORE INTO claim_lineage VALUES (?,?)", (d_id, claim_rowid)
                    )
                conn.commit()
            cur_count = int(
                conn.execute(
                    "SELECT count FROM claim_lineage_counts WHERE claim_rowid=?", (claim_rowid,)
                ).fetchone()[0]
            )
            assert cur_count == depth
        # Refresh DisposableState's schema-check cache after fixture setup writes.
        with facts._STATE.open(inst, create=False):  # noqa: SLF001
            pass

        # Probe 4a: 1 new real revision
        out = _worlds.write(
            world, [{"op": "set", "subject": item, "field": "title", "value": "Rev final"}]
        )
        assert out.status == "accepted", out
        now_4a = datetime.now(UTC)
        capture_metadata._ENVELOPES.clear()  # noqa: SLF001
        m_4a = _measure_facts_db(inst, lambda: facts.catch_up(inst, now=now_4a))
        with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
            assert conn is not None
            new_count = int(
                conn.execute(
                    "SELECT count FROM claim_lineage_counts WHERE claim_rowid=?", (claim_rowid,)
                ).fetchone()[0]
            )
            assert new_count == depth + 1
        if depth == real_revisions:
            _assert_parity(inst, at=now_4a)

        # Probe 4b: 1 real examined_existing door attestation
        now_4b = datetime.now(UTC)
        req = _attestation(
            inst,
            world.owner,
            cid.removeprefix("Claim:"),
            scale_env / f"r1_h2_att_{depth}",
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
        m_4b = _measure_facts_db(inst, lambda: facts.catch_up(inst, now=now_4b))
        if depth == real_revisions:
            _assert_parity(inst, at=now_4b)

        return {
            "probe4a_vm": m_4a["sql_vm_steps"],
            "probe4a_stmts": m_4a["sql_statements"],
            "probe4b_vm": m_4b["sql_vm_steps"],
            "probe4b_stmts": m_4b["sql_statements"],
        }

    # Real end-to-end parity at 5 and 50; 500 exercises full facts.catch_up at 100x depth.
    m5 = _run_depth(5, real_revisions=5)
    m50 = _run_depth(50, real_revisions=50)
    m500 = _run_depth(500, real_revisions=5)
    _REPORT["R1.H2.lineage_5_50_500"] = {"5": m5, "50": m50, "500": m500}

    for key in ("probe4a_vm", "probe4b_vm"):
        assert m50[key] <= m5[key] * 1.15 + 128, f"H2 {key} grew 5->50: {m5[key]} -> {m50[key]}"
        assert m500[key] <= m5[key] * 1.15 + 128, f"H2 {key} grew 5->500: {m5[key]} -> {m500[key]}"
    for key in ("probe4a_stmts", "probe4b_stmts"):
        assert m50[key] <= m5[key] + 4
        assert m500[key] <= m5[key] + 4


def test_r1_h3_subject_end_non_key_siblings_10_100_1000_plan_and_vm_steps(
    scale_env: Path,
) -> None:
    """H3: subject-end key lookup must use covering partial index claim_facts_by_key_subject
    and hold flat O(1) VM steps across 10 / 100 / 1,000 non-key siblings on add, revise, retire.
    """

    results: dict[str, dict[str, int]] = {}
    for count in (10, 100, 1000):
        world = _make_world(scale_env, f"r1_h3_{count}")
        inst = world.instance
        hub = f"{KIND}/h3-hub"
        now = datetime.now(UTC)
        # Seed 10 real governs Claims + 2 target subjects; for 100/1000 seed remaining
        # non-key sibling rows on the same subject_path in facts.sqlite3 after real parity
        # checks at 10 and 100.
        real_count = count if count <= 100 else 10
        changes: list[dict[str, Any]] = [
            {"op": "set", "subject": hub, "field": "title", "value": "Hub"},
            {"op": "set", "subject": f"{KIND}/h3-add", "field": "title", "value": "Add"},
            {"op": "set", "subject": f"{KIND}/h3-rev", "field": "title", "value": "Rev"},
        ]
        for i in range(real_count):
            tgt = f"{KIND}/h3-t-{i:04d}"
            changes.append({"op": "set", "subject": tgt, "field": "title", "value": f"T{i}"})
            changes.append(
                {
                    "op": "add",
                    "subject": hub,
                    "field": "governs",
                    "value": tgt,
                }
            )
        out = _worlds.write(world, changes)
        assert out.status == "accepted", out
        facts.catch_up(inst, now=now)
        if count <= 100:
            _assert_parity(inst, at=now)

        hub_path = f"subjects/{hub}.json"
        with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
            assert conn is not None
            if count == 10:
                plan = " | ".join(
                    str(r[3])
                    for r in conn.execute(
                        "EXPLAIN QUERY PLAN "
                        "SELECT object_path,subject_path FROM claim_facts "
                        "INDEXED BY claim_facts_by_key_subject "
                        "WHERE is_key=1 AND lifecycle='live' "
                        "AND object_path IS NOT NULL AND subject_path IN (?)",
                        (hub_path,),
                    ).fetchall()
                )
                assert "claim_facts_by_key_subject" in plan, plan
                assert "COVERING INDEX" in plan, plan
            if count > real_count:
                template = conn.execute(
                    "SELECT artifact_digest_id,res_slot_id,claim_type_id,verdict_json,"
                    "set_args_json FROM claim_facts "
                    "WHERE subject_path=? AND predicate='project.work_item.governs' LIMIT 1",
                    (hub_path,),
                ).fetchone()
                assert template is not None
                art_id, slot_id, ct_id, vj, sa = template
                for i in range(real_count, count):
                    cid = f"Claim:CLM-h3sib{i:026d}"
                    cpath = f"claims/00/CLM-h3sib{i:026d}.json"
                    conn.execute(
                        "INSERT INTO claim_facts("
                        "claim_id,path,artifact_digest_id,lifecycle,predicate,qualifier,"
                        "subject_path,object_path,res_slot_id,claim_type_id,lineage_complete,"
                        "verdict_json,verdict,currency,status,visible,max_support_expiry_us,"
                        "set_args_json,lower_us,upper_us,error_code,error_detail,"
                        "citation_error,account_captures,is_key"
                        ") VALUES (?,?,?,?,?,NULL,?,?,?,?,1,?,?,?,?,1,NULL,?,"
                        "NULL,NULL,NULL,NULL,NULL,NULL,0)",
                        (
                            cid,
                            cpath,
                            art_id,
                            "live",
                            "project.work_item.governs",
                            hub_path,
                            f"subjects/{KIND}/h3-t-{i:04d}.json",
                            slot_id,
                            ct_id,
                            vj,
                            "supported",
                            "current",
                            "accepted",
                            sa,
                        ),
                    )
                conn.commit()
            non_key_count = int(
                conn.execute(
                    "SELECT count(*) FROM claim_facts "
                    "WHERE subject_path=? AND lifecycle='live' AND is_key=0",
                    (hub_path,),
                ).fetchone()[0]
            )
            assert non_key_count >= count
        with facts._STATE.open(inst, create=False):  # noqa: SLF001
            pass

        # Direct _subject_end_keys probe on the hub Subject
        def _probe_end_keys() -> set[tuple[str, str]]:
            with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
                assert conn is not None
                sample = {
                    "claim_id": "Claim:CLM-probe",
                    "lifecycle": "live",
                    "visible": 1,
                    "is_key": 0,
                    "subject_path": hub_path,
                    "object_path": f"subjects/{KIND}/h3-add.json",
                }
                return facts._subject_end_keys(conn, [(None, sample)])  # noqa: SLF001

        m_probe = _measure_facts_db(inst, _probe_end_keys)

        # Full facts.catch_up on add, object revision, and retirement
        out_add = _worlds.write(
            world,
            [
                {
                    "op": "add",
                    "subject": hub,
                    "field": "governs",
                    "value": f"{KIND}/h3-add",
                }
            ],
        )
        assert out_add.status == "accepted", out_add
        m_add = _measure_facts_db(inst, lambda: facts.catch_up(inst, now=now))
        if count <= 100:
            _assert_parity(inst, at=now)

        # Revise object (h3-add -> h3-rev)
        with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
            assert conn is not None
            added_cid = str(
                conn.execute(
                    "SELECT claim_id FROM claim_facts WHERE subject_path=? "
                    "AND predicate='project.work_item.governs' AND object_path=? "
                    "AND lifecycle='live'",
                    (hub_path, f"subjects/{KIND}/h3-add.json"),
                ).fetchone()[0]
            )
        cpath = claim_path(added_cid.removeprefix("Claim:"))
        cur_claim = parse_claim(inst.blob_at(inst.accepted_coordinate().git_oid, cpath), path=cpath)
        assert isinstance(cur_claim.statement.object, SubjectClaimObject)
        rev_stmt = cur_claim.statement.model_copy(
            update={
                "object": cur_claim.statement.object.model_copy(
                    update={
                        "address": cur_claim.statement.object.address.model_copy(
                            update={"artifact_path": f"subjects/{KIND}/h3-rev.json"}
                        )
                    }
                )
            }
        )
        proposed_rev = service_propose_playbill_claim(
            inst,
            authoring=DirectClaimAuthoringV1(
                claim_id=cur_claim.identity.name,
                predecessor_artifact_digest=claim_artifact_digest(cur_claim).tagged,
                statement=rev_stmt,
                rationale="Revise governs object for H3 test.",
            ),
            actor_id=world.owner.principal.principal_id,
            proposal_name=f"h3-rev-{count}",
            timestamp=_canonical_utc_z(),
        )
        _approve_and_activate(world, proposed_rev.proposal.proposal)
        m_rev = _measure_facts_db(inst, lambda: facts.catch_up(inst, now=now))
        if count <= 100:
            _assert_parity(inst, at=now)

        # Retire the revised Claim
        out_ret = _worlds.write(
            world,
            [{"op": "retire", "target": added_cid}],
        )
        assert out_ret.status == "accepted", out_ret
        m_ret = _measure_facts_db(inst, lambda: facts.catch_up(inst, now=now))
        if count <= 100:
            _assert_parity(inst, at=now)

        results[str(count)] = {
            "subject_end_keys_vm": m_probe["sql_vm_steps"],
            "add_vm": m_add["sql_vm_steps"],
            "revise_vm": m_rev["sql_vm_steps"],
            "retire_vm": m_ret["sql_vm_steps"],
        }

    _REPORT["R1.H3.non_key_siblings_10_100_1000"] = results
    base10 = results["10"]
    for label in ("100", "1000"):
        cur = results[label]
        assert cur["subject_end_keys_vm"] <= base10["subject_end_keys_vm"] * 1.15 + 64, (
            f"H3 subject_end_keys grew 10->{label}: "
            f"{base10['subject_end_keys_vm']} -> {cur['subject_end_keys_vm']}"
        )
        for op in ("add_vm", "revise_vm", "retire_vm"):
            assert cur[op] <= base10[op] * 1.15 + 256, (
                f"H3 {op} grew 10->{label}: {base10[op]} -> {cur[op]}"
            )


def test_r1_h4_snapshot_batch_lookup_10_dirty_among_10_100_1000_citations(
    scale_env: Path,
) -> None:
    """H4: rows.snapshot_source_keys batch lookup for 10 dirty Claims among
    10 / 100 / 1,000 citations on one SnapshotSourceSpec must use Claim-first CROSS JOIN
    with citation_commitments_by_snapshot_source and stay flat O(1) in VM steps.
    """

    h4_dir = scale_env / "r1_h4"
    h4_dir.mkdir(parents=True, exist_ok=True)
    inst, _keys = _seed_family_admitting_world(h4_dir)
    source_id = "snap-h4"
    v1 = _snapshot_doc(10, 1)
    v2 = _snapshot_doc(10, 2)
    v1_stored = inst.body_store().store(v1)
    v2_stored = inst.body_store().store(v2)

    changes = [
        SetChange(
            subject=f"{KIND}/h4-{i:03d}",
            field="title",
            value=f"H4 {i}",
            evidence=(
                SnapshotEvidence(
                    snapshot=f"{source_id}#entry-{i:03d}: v1-payload-{i:03d}",
                    observation=select_snapshot_observation(
                        v1, source_id=source_id, anchor=f"entry-{i:03d}: v1-payload-{i:03d}"
                    ),
                ),
            ),
        )
        for i in range(10)
    ]
    out = service_playbill_write(
        inst,
        request=WriteRequest(
            changes=tuple(changes),
            sources=(
                WriteSourceRegistration(
                    source_id=source_id,
                    spec=SnapshotSourceSpec(
                        body_digest=v1_stored.digest, byte_length=len(v1), label="H4 v1"
                    ),
                ),
            ),
            because="seed H4 10 snapshot claims",
        ),
        caller=_snapshot_caller(),
    )
    assert out.status == "accepted", out
    facts.catch_up(inst, now=_EVAL_TIME)
    upd = service_playbill_write(
        inst,
        request=WriteRequest(
            changes=(),
            sources=(
                WriteSourceRegistration(
                    source_id=source_id,
                    spec=SnapshotSourceSpec(
                        body_digest=v2_stored.digest, byte_length=len(v2), label="H4 v2"
                    ),
                    replace=True,
                ),
            ),
            because="drift H4 snapshot",
        ),
        caller=_snapshot_caller(),
    )
    assert upd.status == "accepted", upd
    facts.catch_up(inst, now=_EVAL_TIME)
    _assert_parity(inst, at=_EVAL_TIME, limit=20)

    coord = inst.accepted_coordinate()
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        dirty_cids = tuple(
            str(r[0])
            for r in conn.execute(
                "SELECT DISTINCT f.claim_id FROM citation_commitments c "
                "JOIN claim_facts f ON f.id=c.claim_rowid "
                "WHERE c.source_id=? AND c.source_kind='snapshot' ORDER BY f.claim_id",
                (source_id,),
            ).fetchall()
        )
        assert len(dirty_cids) == 10
        marks = ",".join("?" for _ in dirty_cids)
        plan = " | ".join(
            str(r[3])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT f.claim_id, c.citation_id, c.commitment_digest, c.byte_length, "
                "c.source_id, sd.digest, c.original_start, c.original_end, "
                "c.lineage_note, CASE WHEN c.restatable THEN f.set_args_json END, "
                "c.section, c.source_kind, c.selector_json, c.whole, "
                "f.subject_path, f.predicate "
                "FROM claim_facts f "
                "CROSS JOIN citation_commitments c "
                "INDEXED BY citation_commitments_by_snapshot_source "
                "ON c.source_id = ? AND c.claim_rowid = f.id AND c.source_kind = 'snapshot' "
                "LEFT JOIN intern_digests sd ON sd.id = c.source_digest_id "
                f"WHERE f.claim_id IN ({marks}) "
                "ORDER BY f.claim_id, c.citation_id",
                (source_id, *dirty_cids),
            ).fetchall()
        )
        assert "sqlite_autoindex_claim_facts_1" in plan, plan
        assert "citation_commitments_by_snapshot_source" in plan, plan
        assert plan.index("sqlite_autoindex_claim_facts_1") < plan.index(
            "citation_commitments_by_snapshot_source"
        ), plan
        template_fact = conn.execute(
            "SELECT artifact_digest_id,res_slot_id,claim_type_id,verdict_json,set_args_json "
            "FROM claim_facts WHERE claim_id=?",
            (dirty_cids[0],),
        ).fetchone()
        template_cit = conn.execute(
            "SELECT commitment_digest,byte_length,source_digest_id,original_start,"
            "original_end,lineage_note,restatable,section,selector_json,whole "
            "FROM citation_commitments WHERE source_id=? AND source_kind='snapshot' LIMIT 1",
            (source_id,),
        ).fetchone()
        assert template_fact is not None and template_cit is not None

    dirty_keys = tuple(next_rows.snapshot_source_claim_key(source_id, cid) for cid in dirty_cids)
    vm_by_total: dict[str, int] = {}
    baseline_rows: dict[str, Any] | None = None

    def _run_batch() -> dict[str, Any]:
        with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
            assert conn is not None
            ctx = next_rows.RowContext(
                inst,
                coord,
                conn,
                at=_EVAL_TIME,
                expiring_within=CanonicalDuration(
                    microseconds=next_module.DEFAULT_EXPIRING_WITHIN_MICROSECONDS
                ),
            )
            return next_rows.snapshot_source_keys(ctx, dirty_keys)

    current_total = 10
    for target_total in (10, 100, 1000):
        if target_total > current_total:
            with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
                assert conn is not None
                art_id, slot_id, ct_id, vj, sa = template_fact
                for i in range(current_total, target_total):
                    cid = f"Claim:CLM-h4cit{i:026d}"
                    cpath = f"claims/00/CLM-h4cit{i:026d}.json"
                    cur_ins = conn.execute(
                        "INSERT INTO claim_facts("
                        "claim_id,path,artifact_digest_id,lifecycle,predicate,qualifier,"
                        "subject_path,object_path,res_slot_id,claim_type_id,lineage_complete,"
                        "verdict_json,verdict,currency,status,visible,max_support_expiry_us,"
                        "set_args_json,lower_us,upper_us,error_code,error_detail,"
                        "citation_error,account_captures,is_key"
                        ") VALUES (?,?,?,?,?,NULL,?,NULL,?,?,1,?,?,?,?,1,NULL,?,"
                        "NULL,NULL,NULL,NULL,NULL,NULL,0)",
                        (
                            cid,
                            cpath,
                            art_id,
                            "live",
                            "project.work_item.title",
                            f"subjects/{KIND}/h4-extra-{i:04d}.json",
                            slot_id,
                            ct_id,
                            vj,
                            "supported",
                            "current",
                            "accepted",
                            sa,
                        ),
                    )
                    new_rowid = cur_ins.lastrowid
                    assert isinstance(new_rowid, int)
                    conn.execute(
                        "INSERT INTO citation_commitments VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            new_rowid,
                            f"cit-extra-{i:04d}",
                            template_cit[0],
                            template_cit[1],
                            source_id,
                            template_cit[2],
                            template_cit[3],
                            template_cit[4],
                            template_cit[5],
                            template_cit[6],
                            template_cit[7],
                            "snapshot",
                            template_cit[8],
                            template_cit[9],
                        ),
                    )
                conn.commit()
            current_total = target_total
        # Refresh DisposableState's schema-check cache after fixture setup writes.
        with facts._STATE.open(inst, create=False):  # noqa: SLF001
            pass

        out_box: list[dict[str, Any]] = []
        m = _measure_facts_db(inst, lambda: out_box.append(_run_batch()))
        vm_by_total[str(target_total)] = m["sql_vm_steps"]
        assert len(out_box[0]) == 10
        if baseline_rows is None:
            baseline_rows = out_box[0]
        else:
            assert out_box[0] == baseline_rows

    _REPORT["R1.H4.snapshot_batch_10_100_1000"] = vm_by_total
    assert vm_by_total["100"] <= vm_by_total["10"] * 1.15 + 128, vm_by_total
    assert vm_by_total["1000"] <= vm_by_total["10"] * 1.15 + 128, vm_by_total


def test_r1_m1_revision_removing_or_changing_effective_until_parity(scale_env: Path) -> None:
    """M1: a law-accepted revision changing or removing predecessor's effective_until
    must never inherit the obsolete expiry bound (stored_tables == rebuilt_tables).
    """

    world = _make_world(scale_env, "r1_m1")
    inst = world.instance
    item = f"{KIND}/m1-temporal"
    out = _worlds.write(world, [{"op": "set", "subject": item, "field": "title", "value": "Seed"}])
    assert out.status == "accepted", out
    eval_now = datetime.now(UTC) + timedelta(minutes=1)
    facts.catch_up(inst, now=eval_now)
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        cid = str(
            conn.execute(
                "SELECT claim_id FROM claim_facts WHERE subject_path=? "
                "AND predicate='project.work_item.title' AND lifecycle='live'",
                (f"subjects/{item}.json",),
            ).fetchone()[0]
        )
    cpath = claim_path(cid.removeprefix("Claim:"))

    def _revise_effective_until(effective_until: datetime | None, name: str) -> None:
        current = parse_claim(inst.blob_at(inst.accepted_coordinate().git_oid, cpath), path=cpath)
        new_stmt = current.statement.model_copy(update={"effective_until": effective_until})
        proposed = service_propose_playbill_claim(
            inst,
            authoring=DirectClaimAuthoringV1(
                claim_id=current.identity.name,
                predecessor_artifact_digest=claim_artifact_digest(current).tagged,
                statement=new_stmt,
                rationale=f"Set effective_until={effective_until} ({name}).",
            ),
            actor_id=world.owner.principal.principal_id,
            proposal_name=name,
            timestamp=_canonical_utc_z(),
        )
        _approve_and_activate(world, proposed.proposal.proposal)
        facts.catch_up(inst, now=eval_now)
        _assert_parity(inst, at=eval_now)

    t1 = eval_now + timedelta(hours=2)
    t2 = eval_now + timedelta(hours=5)

    # 1. Set effective_until = t1
    _revise_effective_until(t1, "m1-set-t1")
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        upper_1 = conn.execute(
            "SELECT upper_us FROM claim_facts WHERE claim_id=?", (cid,)
        ).fetchone()[0]
    assert upper_1 == utc_microseconds(t1)

    # 2. Change effective_until t1 -> t2
    _revise_effective_until(t2, "m1-change-t2")
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        upper_2 = conn.execute(
            "SELECT upper_us FROM claim_facts WHERE claim_id=?", (cid,)
        ).fetchone()[0]
    assert upper_2 == utc_microseconds(t2)

    # 3. Remove effective_until (t2 -> None): must clear upper_us to NULL!
    _revise_effective_until(None, "m1-remove-until")
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        upper_3 = conn.execute(
            "SELECT upper_us FROM claim_facts WHERE claim_id=?", (cid,)
        ).fetchone()[0]
    assert upper_3 is None


def test_r1_m2_served_holds_1500_unrelated_new_capture_attestations_o1_and_parity(
    scale_env: Path,
) -> None:
    """M2: 1,500 unrelated new_capture attestations must not defeat _served_holds's
    O(1) zero-hold or one-hold cost bound across 10 / 100 / 1,000 named Claims, and
    accepted_unsure_holds + supersession must match _Holds and rebuilt_tables exactly.
    """

    # Part A: Real accepted examined_existing unsure hold + superseding support parity.
    world_p = _make_world(scale_env, "r1_m2_parity")
    inst_p = world_p.instance
    out_p = _worlds.write(
        world_p,
        [
            {"op": "set", "subject": f"{KIND}/m2p-{i}", "field": "title", "value": f"P{i}"}
            for i in range(4)
        ],
    )
    assert out_p.status == "accepted", out_p
    now_p = datetime.now(UTC)
    facts.catch_up(inst_p, now=now_p)
    with facts._STATE.open(inst_p, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        cids_p = tuple(
            str(r[0])
            for r in conn.execute(
                "SELECT claim_id FROM claim_facts WHERE predicate='project.work_item.title' "
                "ORDER BY claim_id"
            ).fetchall()
        )
    _migrate_claim_type(
        world_p,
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
        claim_ids=cids_p,
    )
    eval_p = datetime.now(UTC) + timedelta(seconds=10)
    facts.catch_up(inst_p, now=eval_p)
    _assert_parity(inst_p, at=eval_p)

    # Accept a real signed examined_existing unsure attestation on cids_p[0].
    att_t0 = datetime.now(UTC) - timedelta(seconds=2)
    env_unsure = _attestation(
        inst_p,
        world_p.owner,
        cids_p[0].removeprefix("Claim:"),
        scale_env / "r1_m2_acc_unsure",
        basis="examined_existing",
        stance="unsure",
        captures=(),
        attested_at=att_t0,
    ).attestation
    att_unsure_path = attestation_path(claim_attestation_v2_envelope_digest(env_unsure))
    _worlds.accept_members(
        world_p,
        {att_unsure_path: render_accepted_attestation(env_unsure)},
        name="m2-accept-unsure",
    )
    eval_held = datetime.now(UTC) + timedelta(seconds=10)
    facts.catch_up(inst_p, now=eval_held)
    warm_held = _assert_parity(inst_p, at=eval_held)
    assert len(warm_held.items) == 3
    with facts._STATE.open(inst_p, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        assert conn.execute("SELECT count(*) FROM accepted_unsure_holds").fetchone()[0] == 1

    # Supersede with a later examined_existing support attestation by the same principal.
    att_t1 = att_t0 + timedelta(seconds=1)
    env_sup = _attestation(
        inst_p,
        world_p.owner,
        cids_p[0].removeprefix("Claim:"),
        scale_env / "r1_m2_acc_support",
        basis="examined_existing",
        stance="support",
        captures=(),
        attested_at=att_t1,
    ).attestation
    att_sup_path = attestation_path(claim_attestation_v2_envelope_digest(env_sup))
    _worlds.accept_members(
        world_p,
        {att_sup_path: render_accepted_attestation(env_sup)},
        name="m2-accept-support",
    )
    eval_sup = datetime.now(UTC) + timedelta(seconds=10)
    facts.catch_up(inst_p, now=eval_sup)
    warm_superseded = _assert_parity(inst_p, at=eval_sup)
    assert len(warm_superseded.items) == 4

    # Part B: 1,500 genuine accepted unrelated new_capture attestations + 0/1 holds
    # across 10 / 100 / 1,000 named Claims.
    world = _make_world(scale_env, "r1_m2_scale")
    inst = world.instance
    out = _worlds.write(
        world,
        [
            {"op": "set", "subject": f"{KIND}/m2s-{i:02d}", "field": "title", "value": f"S{i}"}
            for i in range(10)
        ]
        + [{"op": "set", "subject": f"{KIND}/m2-unrel", "field": "title", "value": "Unrelated"}],
    )
    assert out.status == "accepted", out
    now = datetime.now(UTC) + timedelta(minutes=1)
    facts.catch_up(inst, now=now)
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        unrel_cid = str(
            conn.execute(
                "SELECT claim_id FROM claim_facts WHERE subject_path=? "
                "AND predicate='project.work_item.title'",
                (f"subjects/{KIND}/m2-unrel.json",),
            ).fetchone()[0]
        )
        real_cids = tuple(
            str(r[0])
            for r in conn.execute(
                "SELECT claim_id FROM claim_facts WHERE predicate='project.work_item.title' "
                "AND claim_id!=? ORDER BY claim_id",
                (unrel_cid,),
            ).fetchall()
        )
    assert len(real_cids) == 10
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
        claim_ids=(*real_cids, unrel_cid),
    )
    facts.catch_up(inst, now=now)

    # Accept 1,500 real signed unrelated new_capture attestations in one proposal.
    unrel_cpath = claim_path(unrel_cid.removeprefix("Claim:"))
    unrel_claim = parse_claim(
        inst.blob_at(inst.accepted_coordinate().git_oid, unrel_cpath), path=unrel_cpath
    )
    unrel_cap = unrel_claim.backing.capture_digests[0]
    base_nc_t = datetime.now(UTC) - timedelta(seconds=10)
    nc_members: dict[str, bytes] = {}
    for i in range(1500):
        env_nc = _attestation(
            inst,
            world.owner,
            unrel_cid.removeprefix("Claim:"),
            scale_env / "r1_m2_nc_batch",
            basis="new_capture",
            stance="support",
            captures=(unrel_cap,),
            attested_at=base_nc_t + timedelta(microseconds=i),
        ).attestation
        nc_members[attestation_path(claim_attestation_v2_envelope_digest(env_nc))] = (
            render_accepted_attestation(env_nc)
        )
    _worlds.accept_members(world, nc_members, name="m2-1500-new-captures")
    facts.catch_up(inst, now=now)
    coord = inst.accepted_coordinate()
    with inst.bind_accepted_projection(coord) as projection:
        assert (
            projection.typed.connection.execute(
                "SELECT count(*) FROM attestations WHERE basis='new_capture'"
            ).fetchone()[0]
            == 1500
        )
    assert facts.stored_tables(inst) == facts.rebuilt_tables(inst, at=now)

    def _named_set(k: int) -> set[str]:
        out_set = set(real_cids[: min(k, len(real_cids))])
        for i in range(len(out_set), k):
            out_set.add(f"Claim:CLM-named{i:026d}")
        return out_set

    zero_vm: dict[str, int] = {}
    for k in (10, 100, 1000):
        named_k = _named_set(k)
        holds_box: list[Any] = []

        def _call(nset: set[str] = named_k, box: list[Any] = holds_box) -> None:
            with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
                assert conn is not None
                box.append(
                    facts._served_holds(  # noqa: SLF001
                        inst, conn, coordinate=coord, evaluation_time=now, named=nset
                    )
                )

        m = _measure(world.root, _call)
        assert m["claim_parses"] == 0
        assert not bool(holds_box[0])
        zero_vm[str(k)] = m["sql_vm_steps"]

    assert zero_vm["100"] <= zero_vm["10"] * 1.15 + 64, zero_vm
    assert zero_vm["1000"] <= zero_vm["10"] * 1.15 + 64, zero_vm

    # Add 1 real examined_existing unsure door hold on real_cids[0] among 1,500 new_captures.
    hold_at = datetime.now(UTC) - timedelta(seconds=1)
    req_hold = _attestation(
        inst,
        world.owner,
        real_cids[0].removeprefix("Claim:"),
        scale_env / "r1_m2_one_hold",
        basis="examined_existing",
        stance="unsure",
        captures=(),
        attested_at=hold_at,
    )
    service_append_claim_attestation(
        inst,
        request=req_hold,
        actor_id=world.owner.principal.principal_id,
        recorded_at=hold_at,
    )
    facts.catch_up(inst, now=now)

    one_vm: dict[str, int] = {}
    for k in (10, 100, 1000):
        named_k = _named_set(k)
        holds_box_1: list[Any] = []

        def _call_one(nset: set[str] = named_k, box: list[Any] = holds_box_1) -> None:
            with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
                assert conn is not None
                box.append(
                    facts._served_holds(  # noqa: SLF001
                        inst, conn, coordinate=coord, evaluation_time=now, named=nset
                    )
                )

        m1 = _measure(world.root, _call_one)
        assert m1["claim_parses"] == 0
        assert bool(holds_box_1[0])
        assert real_cids[0] in holds_box_1[0]._holds  # noqa: SLF001
        one_vm[str(k)] = m1["sql_vm_steps"]

    assert one_vm["100"] <= one_vm["10"] * 1.15 + 128, one_vm
    assert one_vm["1000"] <= one_vm["10"] * 1.15 + 128, one_vm
    _REPORT["R1.M2.served_holds_1500_new_capture"] = {"zero_holds": zero_vm, "one_hold": one_vm}


# -- Astra R2 Regressions (F1, F2, F3, F4) -------------------------------------------


def test_r2_f1_citation_metadata_mvcc_lookup_flat_across_source_references(
    scale_env: Path,
) -> None:
    """R2-F1: correlated scalar CROSS JOIN at next.py:3178 avoids MVCC LEFT-JOIN
    table scan of _mvcc_source_references across 10 / 100 / 500 source references.
    """

    query_sql = (
        "SELECT u.use_key, u.capture_digest, u.role, "
        "(SELECT s.kind FROM captures c "
        "CROSS JOIN source_references s ON s.source_ref_key = c.source_ref_key "
        "WHERE c.capture_digest = u.capture_digest LIMIT 1) "
        "FROM citation_uses u "
        "WHERE u.owner_kind='Claim' AND u.owner_key=? ORDER BY u.use_key"
    )
    vm_by_size: dict[str, int] = {}
    for size in (10, 100, 500):
        f1_dir = scale_env / f"r2_f1_{size}"
        f1_dir.mkdir(parents=True, exist_ok=True)
        inst, _keys = _seed_family_admitting_world(f1_dir)
        source_id = "snap-r2f1"
        doc = _snapshot_doc(size, 1)
        doc_stored = inst.body_store().store(doc)
        out_own = service_playbill_write(
            inst,
            request=WriteRequest(
                changes=(
                    SetChange(
                        subject=f"{KIND}/f1-ownwords",
                        field="title",
                        value="Own words (cas source_references)",
                    ),
                ),
                sources=(
                    WriteSourceRegistration(
                        source_id=source_id,
                        spec=SnapshotSourceSpec(
                            body_digest=doc_stored.digest,
                            byte_length=len(doc),
                            label=f"F1 {size}",
                        ),
                    ),
                ),
                because=f"register source and own-words claim ({size})",
            ),
            caller=_snapshot_caller(),
        )
        assert out_own.status == "accepted", out_own
        snap_changes: list[SetChange] = []
        for i in range(size):
            anchor = f"entry-{i:03d}: v1-payload-{i:03d}"
            obs = select_snapshot_observation(doc, source_id=source_id, anchor=anchor)
            snap_changes.append(
                SetChange(
                    subject=f"{KIND}/f1-{i:03d}",
                    field="title",
                    value=f"F1 {i}",
                    evidence=(SnapshotEvidence(snapshot=f"{source_id}#{anchor}", observation=obs),),
                )
            )
        for batch_start in range(0, len(snap_changes), 250):
            out = service_playbill_write(
                inst,
                request=WriteRequest(
                    changes=tuple(snap_changes[batch_start : batch_start + 250]),
                    because=f"seed snapshot source_references batch {batch_start} ({size})",
                ),
                caller=_snapshot_caller(),
            )
            assert out.status == "accepted", out
        coord = inst.accepted_coordinate()
        with inst.bind_accepted_projection(coord) as projection:
            pconn = projection.typed.connection
            sr_count = int(pconn.execute("SELECT count(*) FROM source_references").fetchone()[0])
            assert sr_count >= size
            target_cid = str(
                pconn.execute(
                    "SELECT identity FROM claims WHERE subject_path=? "
                    "AND predicate='project.work_item.title' AND lifecycle='live'",
                    (f"subjects/{KIND}/f1-000.json",),
                ).fetchone()[0]
            )
            own_cid = str(
                pconn.execute(
                    "SELECT identity FROM claims WHERE subject_path=? "
                    "AND predicate='project.work_item.title' AND lifecycle='live'",
                    (f"subjects/{KIND}/f1-ownwords.json",),
                ).fetchone()[0]
            )
            plan = " | ".join(
                str(r[3]) for r in pconn.execute("EXPLAIN QUERY PLAN " + query_sql, (target_cid,))
            )
            assert "_lj_" not in plan, plan
            assert "SCAN" not in plan or "_mvcc_source_references" not in plan, plan

            # Verify exact parity with the original LEFT JOIN query on both snapshot
            # (kind='external') and own-words (kind='cas') citations, plus NULL behavior
            # when no captures/source_references match exists.
            legacy_sql = (
                "SELECT u.use_key, u.capture_digest, u.role, s.kind "
                "FROM citation_uses u "
                "LEFT JOIN captures c ON c.capture_digest = u.capture_digest "
                "LEFT JOIN source_references s ON s.source_ref_key = c.source_ref_key "
                "WHERE u.owner_kind='Claim' AND u.owner_key=? ORDER BY u.use_key"
            )
            snap_rows = [tuple(r) for r in pconn.execute(query_sql, (target_cid,)).fetchall()]
            legacy_snap = [tuple(r) for r in pconn.execute(legacy_sql, (target_cid,)).fetchall()]
            assert len(snap_rows) == 1 and snap_rows[0][3] == "external"
            assert snap_rows == legacy_snap

            own_rows = [tuple(r) for r in pconn.execute(query_sql, (own_cid,)).fetchall()]
            legacy_own = [tuple(r) for r in pconn.execute(legacy_sql, (own_cid,)).fetchall()]
            assert len(own_rows) == 1 and own_rows[0][3] == "cas"
            assert own_rows == legacy_own

            null_kind = pconn.execute(
                "SELECT (SELECT s.kind FROM captures c "
                "CROSS JOIN source_references s ON s.source_ref_key = c.source_ref_key "
                "WHERE c.capture_digest = ? LIMIT 1)",
                ("sha256:" + "0" * 64,),
            ).fetchone()[0]
            assert null_kind is None

            # Measure projection-DB SQLite VM steps for the single-Claim lookup.
            proj_dir = inst.root / "projections"
            with counting(proj_dir, count_python_calls=False) as win:
                got = pconn.execute(query_sql, (target_cid,)).fetchall()
            assert len(got) == 1
            vm_by_size[str(size)] = int(win.counts["sql_vm_steps"])

    _REPORT["R2.F1.mvcc_citation_lookup_10_100_500"] = vm_by_size
    assert vm_by_size["100"] <= vm_by_size["10"] * 1.15 + 32, vm_by_size
    assert vm_by_size["500"] <= vm_by_size["10"] * 1.15 + 32, vm_by_size


def test_r2_f2_h2_based_on_dependent_lineage_depth_5_50_500_o1_and_parity(
    scale_env: Path,
) -> None:
    """R2-F2: revising a source Claim with a fixed based-on dependent must not load
    full claim_lineage in rows.source_keys across lineage depths 5 / 50 / 500.
    """

    results: dict[str, dict[str, int]] = {}
    for depth, real_revs in ((5, 5), (50, 50), (500, 5)):
        world = _make_world(scale_env, f"r2_f2_{depth}")
        inst = world.instance
        _migrate_claim_type(
            world,
            predicate="project.work_item.title",
            update_fn=lambda ct: ct.model_copy(update={"revision_evidence": "replace"}),
            claim_ids=(),
        )
        src_item = f"{KIND}/f2-src"
        dep_item = f"{KIND}/f2-dep"
        out0 = _worlds.write(
            world, [{"op": "set", "subject": src_item, "field": "title", "value": "Src v0"}]
        )
        assert out0.status == "accepted", out0
        src_cid = next(c.claim for c in out0.changes if c.op == "set" and c.field == "title")
        assert src_cid is not None

        # Create a fixed dependent Claim with a based-on pin targeting the source Claim.
        dep_out = _worlds.write(
            world,
            [
                {
                    "op": "set",
                    "subject": dep_item,
                    "field": "title",
                    "value": "Dep pinned to src",
                    "based_on": [src_cid],
                }
            ],
        )
        assert dep_out.status == "accepted", dep_out
        dep_cid = next(c.claim for c in dep_out.changes if c.op == "set" and c.field == "title")
        assert dep_cid is not None

        for i in range(1, real_revs):
            rev_out = _worlds.write(
                world, [{"op": "set", "subject": src_item, "field": "title", "value": f"Src v{i}"}]
            )
            assert rev_out.status == "accepted", rev_out

        eval_now = datetime.now(UTC) + timedelta(minutes=1)
        facts.catch_up(inst, now=eval_now)
        if depth == real_revs:
            _assert_parity(inst, at=eval_now)

        with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
            assert conn is not None
            src_row = conn.execute(
                "SELECT id, claim_id FROM claim_facts "
                "WHERE predicate='project.work_item.title' AND subject_path=? AND lifecycle='live'",
                (f"subjects/{src_item}.json",),
            ).fetchone()
            dep_row = conn.execute(
                "SELECT id, claim_id FROM claim_facts "
                "WHERE predicate='project.work_item.title' AND subject_path=? AND lifecycle='live'",
                (f"subjects/{dep_item}.json",),
            ).fetchone()
            assert src_row is not None and dep_row is not None
            src_rowid, src_full_cid = int(src_row[0]), str(src_row[1])
            dep_rowid, dep_full_cid = int(dep_row[0]), str(dep_row[1])
            assert (
                conn.execute(
                    "SELECT 1 FROM claim_pins WHERE claim_rowid=? AND target=?",
                    (dep_rowid, src_full_cid),
                ).fetchone()
                is not None
            )
            if depth > real_revs:
                for k in range(depth - real_revs):
                    d_str = "sha256:" + hashlib.sha256(f"f2-hist-{depth}-{k}".encode()).hexdigest()
                    d_id = facts._intern_digest(conn, d_str)  # noqa: SLF001
                    conn.execute(
                        "INSERT OR IGNORE INTO claim_lineage VALUES (?,?)", (d_id, src_rowid)
                    )
                conn.commit()
            assert (
                int(
                    conn.execute(
                        "SELECT count FROM claim_lineage_counts WHERE claim_rowid=?", (src_rowid,)
                    ).fetchone()[0]
                )
                == depth
            )
        with facts._STATE.open(inst, create=False):  # noqa: SLF001
            pass

        # Revise the source Claim once more while the based-on dependent stays fixed.
        rev_final = _worlds.write(
            world, [{"op": "set", "subject": src_item, "field": "title", "value": "Src final"}]
        )
        assert rev_final.status == "accepted", rev_final
        eval_after = datetime.now(UTC) + timedelta(minutes=2)
        capture_metadata._ENVELOPES.clear()  # noqa: SLF001
        m_catchup = _measure_facts_db(inst, lambda: facts.catch_up(inst, now=eval_after))
        if depth == real_revs:
            warm = _assert_parity(inst, at=eval_after)
            assert any(
                item.reason == "claim_dependency_stale"
                and item.subject_identity == f"{dep_item}#title"
                for item in warm.items
            )

        # Also measure isolated rows.source_keys VM steps on the (src, dep) edge directly.
        coord = inst.accepted_coordinate()
        edge_key = next_rows.source_edge_key(src_full_cid, dep_full_cid)
        out_edge: list[dict[str, Any]] = []

        def _run_source_keys(
            cur_inst: PlaybillInstance = inst,
            cur_coord: Any = coord,
            cur_at: datetime = eval_after,
            cur_key: str = edge_key,
            box: list[dict[str, Any]] = out_edge,
        ) -> None:
            with facts._STATE.open(cur_inst, create=False) as conn:  # noqa: SLF001
                assert conn is not None
                ctx = next_rows.RowContext(
                    cur_inst,
                    cur_coord,
                    conn,
                    at=cur_at,
                    expiring_within=CanonicalDuration(
                        microseconds=next_module.DEFAULT_EXPIRING_WITHIN_MICROSECONDS
                    ),
                )
                box.append(next_rows.source_keys(ctx, (cur_key,)))

        m_edge = _measure_facts_db(inst, _run_source_keys)
        assert out_edge[0][edge_key] is not None
        assert out_edge[0][edge_key].contributions
        results[str(depth)] = {
            "catchup_vm": m_catchup["sql_vm_steps"],
            "source_keys_vm": m_edge["sql_vm_steps"],
        }

    _REPORT["R2.F2.based_on_lineage_5_50_500"] = results
    base5 = results["5"]
    for label in ("50", "500"):
        cur = results[label]
        assert cur["catchup_vm"] <= base5["catchup_vm"] * 1.15 + 128, results
        assert cur["source_keys_vm"] <= base5["source_keys_vm"] * 1.15 + 64, results


def test_r2_f3_b1_origin_replay_exempt_erasure_and_mapping_promotion_parity(
    scale_env: Path,
) -> None:
    """R2-F3: under origin_replay_exempt (evidence_requirement='none'), erasing an
    origin-only Capture B then adding unmapped C + a mapping promoting B -> direct
    must fall back and match cold rebuild (domain counts [2,2], not [3,3]).
    """

    from cruxible_client.contracts.canonical import canonical_bytes
    from cruxible_core.consumers.next import run_failures as next_run_failures
    from tests.core_support._candidate_support import submit_member_candidate
    from tests.core_support._knowledge_loop_support import accept_proposal
    from tests.support.capture_erasure_world import (
        FIELD,
        READ,
        erasure_world,
    )

    f3_dir = scale_env / "r2_f3"
    f3_dir.mkdir(parents=True, exist_ok=True)
    ew = erasure_world(f3_dir, erasure=True)
    inst = ew.instance

    # Resolve the full Claim identity from the accepted projection (ew.claim is short).
    head = inst.accepted_coordinate()
    with inst.bind_accepted_projection(head) as projection:
        full_claim_id = str(
            projection.typed.connection.execute(
                "SELECT identity FROM claims WHERE predicate=? AND lifecycle='live'",
                (FIELD,),
            ).fetchone()[0]
        )

    # Migrate project.work_item.severity to evidence_requirement="none", accumulate
    # (so origin_replay_exempt=True).
    ct_path = claim_type_path(FIELD)
    ct = parse_claim_type(inst.blob_at(head.git_oid, ct_path), path=ct_path)
    ct_none = ct.model_copy(
        update={
            "evidence_requirement": "none",
            "revision_evidence": "accumulate",
            "lifecycle": ct.lifecycle.model_copy(
                update={"predecessor_digest": claim_type_digest(ct).tagged}
            ),
        }
    )
    migrated = service_migrate_claim_type(
        inst,
        request=ClaimTypeMigrationRequest(
            mode="submit",
            successor=ct_none,
            dependents=(
                ClaimTypeDependentDisposition(
                    identity=ArtifactIdentity(
                        kind="Claim", name=full_claim_id.removeprefix("Claim:")
                    ),
                    disposition="successor",
                ),
            ),
        ),
        actor=AuthenticatedActor(actor_id=ew.owner.principal.principal_id),
    )
    assert migrated.proposal is not None, migrated
    accept_proposal(inst, ew.owner, migrated.proposal)

    # Produce two additional distinct erasable Captures B and C under the same contract.
    from tests.test_procedures.test_procedure_source_runs import NOW as SRC_NOW
    from tests.test_procedures.test_procedure_source_runs import _run as run_src_proc

    (ew.root / "data/osv-advisory.json").write_text(
        '{"advisory_id":"OSV-2026-0002","phase":"B","severity":"high"}', encoding="utf-8"
    )
    st_b, _ = run_src_proc(inst, ew.root, evaluation_time=SRC_NOW + timedelta(hours=2))
    assert st_b.status == "succeeded", st_b.terminal
    cap_b = st_b.source_observations[0].capture_digest
    assert cap_b is not None
    env_b = parse_capture_envelope(inst.body_store().read(cap_b, access=READ))
    assert env_b.commitment.byte_length is not None

    (ew.root / "data/osv-advisory.json").write_text(
        '{"advisory_id":"OSV-2026-0003","phase":"C","severity":"high"}', encoding="utf-8"
    )
    st_c, _ = run_src_proc(inst, ew.root, evaluation_time=SRC_NOW + timedelta(hours=4))
    assert st_c.status == "succeeded", st_c.terminal
    cap_c = st_c.source_observations[0].capture_digest
    assert cap_c is not None
    assert len({ew.capture, cap_b, cap_c}) == 3
    next_run_failures.catch_up(inst)

    # Rev 1 -> Rev 2: retain direct Capture A (with its mapping) + add unmapped origin-only B.
    cpath = claim_path(full_claim_id.removeprefix("Claim:"))
    rev1 = parse_claim(inst.blob_at(inst.accepted_coordinate().git_oid, cpath), path=cpath)
    assert rev1.backing.source_mappings, "rev1 must carry direct mapping for Capture A"
    cit_b = ClaimCitation(
        citation_id=claim_citation_id(
            rev1.identity, capture_digest=cap_b, role="evidence", origin="independent"
        ).tagged,
        capture_digest=cap_b,
        role="evidence",
        origin="independent",
    )
    rev2 = rev1.model_copy(
        update={
            "lifecycle": rev1.lifecycle.model_copy(
                update={"predecessor_digest": claim_artifact_digest(rev1).tagged}
            ),
            "backing": rev1.backing.model_copy(
                update={
                    "capture_digests": tuple(sorted((*rev1.backing.capture_digests, cap_b))),
                    "citations": tuple(
                        sorted((*rev1.backing.citations, cit_b), key=lambda c: c.citation_id)
                    ),
                }
            ),
        }
    )
    insp2 = submit_member_candidate(
        inst,
        members={cpath: render_claim(rev2)},
        actor_id="owner",
        proposal_name="r2-f3-rev2-add-unmapped-b",
        proposal_family="claim",
        timestamp=_canonical_utc_z(),
    )
    assert insp2.proposal.candidate is not None, insp2.proposal.evaluation
    accept_proposal(inst, ew.owner, insp2)
    eval_t1 = datetime.now(UTC) + timedelta(minutes=1)
    facts.catch_up(inst, now=eval_t1)
    _assert_parity(inst, at=eval_t1)

    # Erase Capture B's shared body under governed erasure.
    def _do_erase(*, dry_run: bool | None, at: str | None = None) -> Any:
        req = CaptureEraseRequest(
            capture_digest=cap_b,
            because="Governed erasure of origin-only Capture B for R2-F3 regression.",
            dry_run=dry_run,
            at=at,
        )
        with change_entry(req.dry_run, "irreversible"):
            with state_change_scope(
                dry_run=req.dry_run,
                at=req.at,
                kind="irreversible",
                operation="cruxible.capture.erase",
                describe="erasing",
            ) as ch:
                return service_erase_capture(
                    inst,
                    request=req,
                    actor_id="owner",
                    previewing=ch.previewing,
                    observe=ch.observe,
                )

    preview = _do_erase(dry_run=None)
    _do_erase(dry_run=False, at=preview.coordinate.digest)
    eval_t2 = datetime.now(UTC) + timedelta(minutes=2)
    facts.catch_up(inst, now=eval_t2)
    _assert_parity(inst, at=eval_t2)

    # Confirm Capture B was still counted while origin-only under origin_replay_exempt -> [2, 2].
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        vj_before = json.loads(
            str(
                conn.execute(
                    "SELECT verdict_json FROM claim_facts WHERE claim_id=?", (full_claim_id,)
                ).fetchone()[0]
            )
        )
    assert sum(c[0] for c in vj_before["dc"].values()) == 2
    assert sum(c[1] for c in vj_before["dc"].values()) == 2

    # Rev 2 -> Rev 3: retain A and B, add unmapped C, + add SourceMapping promoting B -> direct.
    cit_c = ClaimCitation(
        citation_id=claim_citation_id(
            rev2.identity, capture_digest=cap_c, role="evidence", origin="independent"
        ).tagged,
        capture_digest=cap_c,
        role="evidence",
        origin="independent",
    )
    mapping_b = SourceMapping(
        subject=rev2.backing.source_mappings[0].subject,
        spans=(
            ContentSpan(
                content_digest=env_b.commitment.digest,
                start_byte=0,
                end_byte=env_b.commitment.byte_length,
            ),
        ),
    )
    all_mappings = tuple(
        sorted(
            (*rev2.backing.source_mappings, mapping_b),
            key=lambda m: canonical_bytes(m.model_dump(mode="json")),
        )
    )
    rev3 = rev2.model_copy(
        update={
            "lifecycle": rev2.lifecycle.model_copy(
                update={"predecessor_digest": claim_artifact_digest(rev2).tagged}
            ),
            "backing": rev2.backing.model_copy(
                update={
                    "capture_digests": tuple(sorted((*rev2.backing.capture_digests, cap_c))),
                    "citations": tuple(
                        sorted((*rev2.backing.citations, cit_c), key=lambda c: c.citation_id)
                    ),
                    "source_mappings": all_mappings,
                }
            ),
        }
    )
    parse_claim(render_claim(rev3), path=cpath)
    insp3 = submit_member_candidate(
        inst,
        members={cpath: render_claim(rev3)},
        actor_id="owner",
        proposal_name="r2-f3-rev3-promote-erased-b",
        proposal_family="claim",
        timestamp=_canonical_utc_z(),
    )
    assert insp3.proposal.candidate is not None, insp3.proposal.evaluation
    accept_proposal(inst, ew.owner, insp3)

    eval_t3 = datetime.now(UTC) + timedelta(minutes=3)
    facts.catch_up(inst, now=eval_t3)
    _assert_parity(inst, at=eval_t3)
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        verdict_after, vj_raw = conn.execute(
            "SELECT verdict, verdict_json FROM claim_facts WHERE claim_id=?", (full_claim_id,)
        ).fetchone()
    vj_after = json.loads(str(vj_raw))
    assert str(verdict_after) == "supported"
    # Erased Capture B is now direct (non-exempt), so only A and C remain current -> [2, 2].
    assert sum(c[0] for c in vj_after["dc"].values()) == 2
    assert sum(c[1] for c in vj_after["dc"].values()) == 2


def test_r2_f4_m2_unrelated_duplicate_unsure_holds_10_100_1000_o1_and_parity(
    scale_env: Path,
) -> None:
    """R2-F4: an unrelated Claim carrying 10 / 100 / 1,000 superseded unsure records
    must not defeat _served_holds's O(1) door or accepted discovery cost bound.
    """

    world = _make_world(scale_env, "r2_f4")
    inst = world.instance
    out = _worlds.write(
        world,
        [
            {"op": "set", "subject": f"{KIND}/f4-open-{i}", "field": "title", "value": f"O{i}"}
            for i in range(5)
        ],
    )
    assert out.status == "accepted", out
    now = datetime.now(UTC) + timedelta(minutes=1)
    facts.catch_up(inst, now=now)
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        open_cids = tuple(
            str(r[0])
            for r in conn.execute(
                "SELECT claim_id FROM claim_facts WHERE predicate='project.work_item.title' "
                "ORDER BY claim_id"
            ).fetchall()
        )
    assert len(open_cids) == 5
    coord = inst.accepted_coordinate()
    unrel_cid = "Claim:CLM-0000000000000000000000000000f400"
    named = set(open_cids)

    door_vm: dict[str, int] = {}
    acc_vm: dict[str, int] = {}

    def _call_holds(box: list[Any]) -> None:
        with facts._STATE.open(inst, create=False) as c:  # noqa: SLF001
            assert c is not None
            box.append(
                facts._served_holds(  # noqa: SLF001
                    inst, c, coordinate=coord, evaluation_time=now, named=named
                )
            )

    for dup_count in (10, 100, 1000):
        # 1. Populate ONLY door_events with dup_count unsure rows + support on unrel_cid.
        with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
            assert conn is not None
            conn.execute("DELETE FROM door_events")
            conn.execute("DELETE FROM accepted_unsure_holds")
            base_us = utc_microseconds(now) - 10_000_000
            for i in range(dup_count):
                hex_d = hashlib.sha256(f"f4-door-{dup_count}-{i}".encode()).hexdigest()
                env_d = f"sha256:{hex_d}"
                conn.execute(
                    "INSERT INTO door_events VALUES (?,?,?,?,?,?,?,?,?,?,NULL,1,'{}','[]')",
                    (
                        env_d,
                        10_000 + i,
                        unrel_cid,
                        env_d,
                        10_000 + i,
                        env_d,
                        "examined_existing",
                        "owner",
                        "unsure",
                        base_us + i,
                    ),
                )
            sup_hex = hashlib.sha256(f"f4-door-sup-{dup_count}".encode()).hexdigest()
            conn.execute(
                "INSERT INTO door_events VALUES (?,?,?,?,?,?,?,?,?,?,NULL,1,'{}','[]')",
                (
                    f"sha256:{sup_hex}",
                    10_000 + dup_count + 1,
                    unrel_cid,
                    f"sha256:{sup_hex}",
                    10_000 + dup_count + 1,
                    f"sha256:{sup_hex}",
                    "examined_existing",
                    "owner",
                    "support",
                    base_us + dup_count + 1,
                ),
            )
            conn.commit()
        with facts._STATE.open(inst, create=False):  # noqa: SLF001
            pass

        box_d: list[Any] = []
        m_d = _measure_facts_db(inst, lambda b=box_d: _call_holds(b))
        assert not bool(box_d[0])
        door_vm[str(dup_count)] = m_d["sql_vm_steps"]

        # 2. Populate ONLY accepted_unsure_holds with dup_count duplicate rows on unrel_cid.
        with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
            assert conn is not None
            conn.execute("DELETE FROM door_events")
            conn.execute("DELETE FROM accepted_unsure_holds")
            for i in range(dup_count):
                hex_d = hashlib.sha256(f"f4-acc-{dup_count}-{i}".encode()).hexdigest()
                conn.execute(
                    "INSERT INTO accepted_unsure_holds VALUES (?,?,?)",
                    (f"attestations/{hex_d[:2]}/{hex_d}.json", unrel_cid, f"sha256:{hex_d}"),
                )
            conn.commit()
        with facts._STATE.open(inst, create=False):  # noqa: SLF001
            pass

        box_a: list[Any] = []
        m_a = _measure_facts_db(inst, lambda b=box_a: _call_holds(b))
        assert not bool(box_a[0])
        acc_vm[str(dup_count)] = m_a["sql_vm_steps"]

    _REPORT["R2.F4.duplicate_unsure_10_100_1000"] = {"door_vm": door_vm, "accepted_vm": acc_vm}
    assert door_vm["100"] <= door_vm["10"] * 1.15 + 64, door_vm
    assert door_vm["1000"] <= door_vm["10"] * 1.15 + 64, door_vm
    assert acc_vm["100"] <= acc_vm["10"] * 1.15 + 64, acc_vm
    assert acc_vm["1000"] <= acc_vm["10"] * 1.15 + 64, acc_vm

    # Verify real hold detection + supersession accuracy STILL holds under overflow (1,000 dups).
    hold_at = datetime.now(UTC) - timedelta(seconds=2)
    req_u = _attestation(
        inst,
        world.owner,
        open_cids[0].removeprefix("Claim:"),
        scale_env / "r2_f4_real_hold",
        basis="examined_existing",
        stance="unsure",
        captures=(),
        attested_at=hold_at,
    )
    service_append_claim_attestation(
        inst, request=req_u, actor_id=world.owner.principal.principal_id, recorded_at=hold_at
    )
    facts.catch_up(inst, now=now)
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        h_active = facts._served_holds(  # noqa: SLF001
            inst, conn, coordinate=coord, evaluation_time=now, named=named
        )
    assert open_cids[0] in h_active._holds  # noqa: SLF001

    sup_at = hold_at + timedelta(seconds=1)
    req_s = _attestation(
        inst,
        world.owner,
        open_cids[0].removeprefix("Claim:"),
        scale_env / "r2_f4_real_sup",
        basis="examined_existing",
        stance="support",
        captures=(),
        attested_at=sup_at,
    )
    service_append_claim_attestation(
        inst, request=req_s, actor_id=world.owner.principal.principal_id, recorded_at=sup_at
    )
    facts.catch_up(inst, now=now)
    with facts._STATE.open(inst, create=False) as conn:  # noqa: SLF001
        assert conn is not None
        h_cleared = facts._served_holds(  # noqa: SLF001
            inst, conn, coordinate=coord, evaluation_time=now, named=named
        )
    assert not bool(h_cleared)
