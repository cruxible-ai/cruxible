"""Shared-evidence retirement authority for delegated Line settlement (W3D / Option A).

Exercises a real governed Line with two ClaimTypes (1-day and 30-day freshness
windows) whose live Claims hold separate ClaimEvidenceAttachments citing the
exact same shared Capture (same envelope and CAS body), plus an ``accumulate``
ClaimType for optional-retirement checks.

Verifies ``dev.law/shared-evidence-retirement-authority``:
- Freshness evaluates independently per Claim at simulated Day 2.
- Case A: a real governed Line revising the 1-day Claim with ONLY its
  compiler-proved required attachment retirement settles cleanly, leaves the
  30-day Claim, its live attachment, and shared Capture envelope/CAS bytes
  unchanged, preserves historical and current readback, and replays cleanly.
- Case B: augmenting that exact replacement with the 30-day Claim's attachment
  retirement refuses atomically with zero durable effects EVEN WHEN retiring
  that attachment independently passes semantic validation as a held-citation
  rebind under separate authority.
- Case C: standalone, optional (under ``accumulate`` or same-statement revision),
  new-attachment, mutated-payload, and mismatched predecessor/owner/slot
  attachment retirements refuse atomically with zero durable effects, and
  ``evaluate_procedure_mandate`` carries no namespace-wide exception.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle, ArtifactPin
from cruxible_client.contracts.candidates import canonical_candidate_timestamp
from cruxible_client.contracts.captures import parse_capture_envelope
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.claim_evidence_attachments import (
    ClaimEvidenceAttachment,
    claim_evidence_digest,
    claim_evidence_id,
    claim_evidence_path,
    mandate_namespace_target_paths,
    parse_claim_evidence,
    prove_required_attachment_retirement,
    render_claim_evidence,
)
from cruxible_client.contracts.claim_types import (
    ClaimEvidenceFreshness,
    ClaimFreshnessDuration,
    ClaimInverse,
    claim_type_digest,
    claim_type_path,
    render_claim_type,
)
from cruxible_client.contracts.claims import (
    ClaimBacking,
    LiteralClaimObject,
    NoneClaimObject,
    build_claim_citation,
    claim_artifact_digest,
    claim_statement_address,
    claim_statement_digest,
    parse_claim,
    render_claim,
)
from cruxible_client.contracts.procedure_mandates import (
    MandateClaimScope,
    MandateCondition,
    ProcedureMandate,
    ProcedureMandateInvocation,
    evaluate_procedure_mandate,
    procedure_mandate_digest,
    procedure_mandate_path,
    render_procedure_mandate,
)
from cruxible_client.contracts.procedures.graph import compute_procedure_definition_digest
from cruxible_client.contracts.procedures.line_specs import (
    LineSpec,
    line_identity_digest,
    line_spec_digest,
    line_spec_path,
    render_line_spec,
)
from cruxible_client.contracts.proposal_models import ProposalSettleSubmission
from cruxible_client.contracts.query.definitions import (
    query_definition_digest,
    query_definition_path,
    render_query_definition,
)
from cruxible_client.contracts.subjects import render_subject, subject_path
from cruxible_core.indexes.projection import AcceptedCoordinate, AcceptedProjectionCoordinate
from cruxible_core.procedures.egress import (
    TerminalAuthorityRefusal,
    TerminalEgressRequestV2,
    require_procedure_mandate,
)
from cruxible_core.procedures.execution import ProcedureRunAdmission
from cruxible_core.procedures.proposal_delivery import select_settle_mandate
from cruxible_core.procedures.terminal_services import (
    ProposalDeliveryRefused,
    ProposalTerminalAdapter,
)
from cruxible_core.proposals.delegated_authority import (
    delegated_authority_issues,
    mandate_coverage,
    settle_scope_gaps,
)
from cruxible_core.proposals.proposals import (
    AuthenticatedActor,
    ProposalAdmissionRequest,
    evaluate_proposal_tree,
)
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
from cruxible_core.service.evidence.attachments import active_claim_evidence_attachments
from cruxible_core.service.evidence.evidence import service_evaluate_playbill_claim_verdict
from cruxible_core.service.procedures.procedure_runs import (
    LineRunRequest,
    service_run_playbill_line,
)
from tests.core_support._light_capture_support import file_contract as capture_contract
from tests.support.claims_terminals import delivery_definition
from tests.support.mandates import procedure_mandate, scope_changes
from tests.support.procedures import contract_files, procedure_members
from tests.test_procedures import test_procedure_source_runs as fixtures
from tests.test_procedures.test_procedure_proposal_delivery import (
    SUBJECT_ID,
    SUBJECT_KIND,
    _claim_type,
    _subject,
)
from tests.test_procedures.test_procedure_settlement_delivery import _condition

PRED_1DAY = "security.advisory.daily_severity"
PRED_30DAY = "security.advisory.monthly_severity"
PRED_ACCUM = "security.advisory.accum_severity"

DAY_US = 86_400_000_000
T0 = datetime(2026, 10, 9, 12, 0, 0, tzinfo=UTC)
T_SHARED = T0 + timedelta(minutes=5)
T_ATTACH = T0 + timedelta(minutes=10)
T_DAY2 = T0 + timedelta(days=2)

OWNER_ACTOR = AuthenticatedActor(actor_id="owner")
ACCESS = BodyAccessContext(principal_id="owner", can_read_body=True)


@dataclass(frozen=True)
class SharedEvidenceWorld:
    instance: PlaybillInstance
    root: Path
    owner: Any
    line_1day: LineSpec
    line_1day_propose: LineSpec
    line_seed: LineSpec
    line_seed_propose: LineSpec
    admission_1day: ProcedureRunAdmission
    request_1day: TerminalEgressRequestV2
    admission_seed: ProcedureRunAdmission
    request_seed: TerminalEgressRequestV2
    mandate_1day: ProcedureMandate
    mandate_1day_digest: str
    mandate_seed: ProcedureMandate
    mandate_seed_digest: str
    claim_1day_id: str
    claim_30day_id: str
    claim_accum_id: str
    claim_1day_path: str
    claim_30day_path: str
    claim_accum_path: str
    att_1day_path: str
    att_30day_path: str
    att_accum_path: str
    shared_capture_digest: str
    shared_envelope_bytes: bytes
    shared_body_digest: str
    shared_cas_body_bytes: bytes
    coord_before: AcceptedProjectionCoordinate
    coord_before_attachments: AcceptedProjectionCoordinate


def _fresh_claim_type(
    predicate: str,
    *,
    stale_days: int,
    revision_evidence: str,
    with_inverse: bool = False,
) -> Any:
    base = _claim_type(capture_contract().identity.name)
    updates: dict[str, Any] = {
        "identity": ArtifactIdentity(kind="ClaimType", name=predicate),
        "predicate": predicate,
        "revision_evidence": revision_evidence,
        "evidence_freshness": ClaimEvidenceFreshness(
            stale_after=ClaimFreshnessDuration(microseconds=stale_days * DAY_US)
        ),
    }
    if with_inverse:
        updates["inverse"] = ClaimInverse(
            key={"kind": "slot"},
            evidence_rules=("workspace-record",),
        )
    return base.model_copy(update=updates)


def _run_line(
    instance: PlaybillInstance,
    root: Path,
    line: LineSpec,
    *,
    now: datetime,
    caller_rung: int = 3,
) -> Any:
    identity_digest = line_identity_digest(line.identity)
    return service_run_playbill_line(
        instance,
        path_identity_digest=identity_digest,
        request=LineRunRequest(line=identity_digest, occurrence_id=None, evaluation_time=None),
        actor_context=fixtures._actor(instance).model_copy(update={"timestamp": now}),
        caller_rung=caller_rung,
        provider_runtime_operator=fixtures._Operator(fixtures._WorkspaceInvoker()),  # type: ignore[arg-type]
        workspace_file_reader=fixtures._reader(instance, root),
        daemon_clock=fixtures._TestClock(now),
    )


def _run_admission_and_request(
    instance: PlaybillInstance,
    run_id: str,
) -> tuple[ProcedureRunAdmission, TerminalEgressRequestV2]:
    """Read the real recorded ProcedureRunAdmission and TerminalEgressRequestV2 for ``run_id``."""

    import cruxible_core.service.procedures.procedure_runs as proc_service
    from cruxible_core.exhaust.records import parse_journal_payload
    from cruxible_core.procedures.execution import parse_admission_payload
    from cruxible_core.procedures.terminal_payloads import join_terminal_egress_payload

    journal, _root = proc_service._journal(instance)
    stream = proc_service._stream(instance)
    bodies = instance.body_store()
    admission: ProcedureRunAdmission | None = None
    request: TerminalEgressRequestV2 | None = None
    for partition_id in journal.partition_ids(stream):
        for stored in journal.all_records(stream, partition_id):
            if stored.record.run_id != run_id:
                continue
            payload = parse_journal_payload(
                bodies.read(stored.record.payload_digest, access=ACCESS)
            )
            if stored.record.event_kind == "admission_bound":
                admission = parse_admission_payload(payload, bodies=bodies, access=ACCESS).admission
            elif stored.record.event_kind == "terminal_egress":
                joined = join_terminal_egress_payload(
                    payload, lambda digest: bodies.read(digest, access=ACCESS)
                )
                if "request" in joined:
                    request = TerminalEgressRequestV2.model_validate(joined["request"])
    assert admission is not None and request is not None
    return admission, request


def _egress(state: Any) -> Any:
    assert len(state.terminal_egress) == 1, state
    return state.terminal_egress[0]


def _build_attachment(
    claim_raw: bytes,
    *,
    claim_member_path: str,
    capture_digest: str,
    provenance_pins: tuple[ArtifactPin, ...],
    source_mappings: tuple[Any, ...] = (),
) -> tuple[str, ClaimEvidenceAttachment]:
    claim = parse_claim(claim_raw, path=claim_member_path)
    art_digest = claim_artifact_digest(claim).tagged
    stmt_digest = claim_statement_digest(claim.statement).tagged
    citation = build_claim_citation(
        claim.identity,
        capture_digest=capture_digest,
        role="evidence",
        origin="independent",
    )
    ev_id = claim_evidence_id(
        claim.identity,
        claim_artifact_digest=art_digest,
        claim_statement_digest=stmt_digest,
        citations=(citation,),
    )
    stmt_addr = claim_statement_address(claim_member_path)
    bound_mappings = tuple(
        mapping.model_copy(update={"subject": stmt_addr}) for mapping in source_mappings
    )
    att = ClaimEvidenceAttachment(
        identity=ArtifactIdentity(kind="ClaimEvidence", name=ev_id),
        claim=claim.identity,
        claim_artifact_digest=art_digest,
        claim_statement_digest=stmt_digest,
        backing=ClaimBacking(
            referent_context=claim.backing.referent_context,
            capture_digests=(capture_digest,),
            citations=(citation,),
            source_mappings=bound_mappings,
        ),
        pins=provenance_pins,
    )
    return claim_evidence_path(ev_id), att


def _retire_attachment(att_raw: bytes, *, att_path: str) -> bytes:
    att = parse_claim_evidence(att_raw, path=att_path)
    retired = att.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired",
                predecessor_digest=claim_evidence_digest(att).tagged,
            )
        }
    )
    return render_claim_evidence(retired)


def _assert_shared_capture_intact(world: SharedEvidenceWorld) -> None:
    store = world.instance.body_store()
    env_bytes = store.read(world.shared_capture_digest, access=ACCESS)
    assert env_bytes == world.shared_envelope_bytes
    env = parse_capture_envelope(env_bytes)
    assert env.source_effective_time is None
    assert env.commitment.digest == world.shared_body_digest
    assert env.commitment.materialization in {"cas", "ledger"}
    assert store.read(world.shared_body_digest, access=ACCESS) == world.shared_cas_body_bytes


def _durable_state_snapshot(
    instance: PlaybillInstance,
) -> tuple[AcceptedProjectionCoordinate, tuple[str, ...], tuple[tuple[str, int], ...]]:
    """Snapshot accepted coordinate, all refs/proposals/* refs, and exhaust proposal files."""

    refs_raw = subprocess.check_output(
        [
            "git",
            "-C",
            str(instance.root / "ledger.git"),
            "for-each-ref",
            "--format=%(refname) %(objectname)",
            "refs/proposals",
        ],
        text=True,
    )
    proposal_refs = tuple(sorted(line for line in refs_raw.splitlines() if line))
    exhaust_root = instance.root / "exhaust"
    exhaust_files = tuple(
        sorted(
            (str(path.relative_to(exhaust_root)), path.stat().st_size)
            for path in exhaust_root.rglob("*")
            if path.is_file()
        )
    )
    return instance.accepted_coordinate(), proposal_refs, exhaust_files


def _assert_shared_expiration(
    verdict: Any,
    *,
    shared_capture_digest: str,
    expected_expires_at: datetime | None,
) -> None:
    """Assert presence or absence and exact ``expires_at`` of the shared Capture entry."""

    matches = [
        exp for exp in verdict.freshness_expirations if exp.capture_digest == shared_capture_digest
    ]
    if expected_expires_at is None:
        assert matches == [], (
            f"Shared capture {shared_capture_digest} unexpectedly remained in "
            f"freshness_expirations: {matches}"
        )
        return
    assert len(matches) == 1, (
        f"Expected exactly one freshness_expirations entry for shared capture "
        f"{shared_capture_digest}; got {verdict.freshness_expirations}"
    )
    assert matches[0].observed_at == T_SHARED
    assert matches[0].expires_at == expected_expires_at


def _assert_coordinate_readback(
    instance: PlaybillInstance,
    *,
    coord_before: AcceptedProjectionCoordinate,
    coord_current: AcceptedProjectionCoordinate,
    claim_1day_id: str,
    claim_30day_id: str,
    att_1day_path: str,
    att_30day_path: str,
    shared_capture_digest: str,
    expect_1day_settled: bool,
) -> None:
    """Verify evidence readback and freshness at BOTH current and historical coordinates."""

    exp_1day = T_SHARED + timedelta(days=1)
    exp_30day = T_SHARED + timedelta(days=30)

    # Historical coordinate: 1-day attachment MUST still be live citing shared Capture.
    with instance.historical_read(coord_before):
        hist_atts_1 = active_claim_evidence_attachments(instance, coord_before, claim_1day_id)
        assert [p for p, _a in hist_atts_1] == [att_1day_path]
        assert hist_atts_1[0][1].backing.capture_digests == (shared_capture_digest,)
        hist_atts_30 = active_claim_evidence_attachments(instance, coord_before, claim_30day_id)
        assert [p for p, _a in hist_atts_30] == [att_30day_path]
        assert hist_atts_30[0][1].backing.capture_digests == (shared_capture_digest,)

    hist_v1_day0 = service_evaluate_playbill_claim_verdict(
        instance,
        claim_identity=claim_1day_id,
        evaluation_time=T_ATTACH + timedelta(minutes=5),
        at=AcceptedCoordinate.from_internal(coord_before),
    ).verdict
    assert (hist_v1_day0.verdict, hist_v1_day0.currency) == ("supported", "current")
    _assert_shared_expiration(
        hist_v1_day0,
        shared_capture_digest=shared_capture_digest,
        expected_expires_at=exp_1day,
    )
    hist_v1_day2 = service_evaluate_playbill_claim_verdict(
        instance,
        claim_identity=claim_1day_id,
        evaluation_time=T_DAY2,
        at=AcceptedCoordinate.from_internal(coord_before),
    ).verdict
    assert (hist_v1_day2.verdict, hist_v1_day2.currency) == ("stale_evidence", "stale")
    _assert_shared_expiration(
        hist_v1_day2,
        shared_capture_digest=shared_capture_digest,
        expected_expires_at=exp_1day,
    )
    assert exp_1day < T_DAY2
    hist_v30_day2 = service_evaluate_playbill_claim_verdict(
        instance,
        claim_identity=claim_30day_id,
        evaluation_time=T_DAY2,
        at=AcceptedCoordinate.from_internal(coord_before),
    ).verdict
    assert (hist_v30_day2.verdict, hist_v30_day2.currency) == ("supported", "current")
    _assert_shared_expiration(
        hist_v30_day2,
        shared_capture_digest=shared_capture_digest,
        expected_expires_at=exp_30day,
    )
    assert exp_30day > T_DAY2

    # Current coordinate: 30-day attachment is always live & current; 1-day depends on settlement.
    curr_atts_30 = active_claim_evidence_attachments(instance, coord_current, claim_30day_id)
    assert [p for p, _a in curr_atts_30] == [att_30day_path]
    assert curr_atts_30[0][1].backing.capture_digests == (shared_capture_digest,)
    curr_v30_day2 = service_evaluate_playbill_claim_verdict(
        instance,
        claim_identity=claim_30day_id,
        evaluation_time=T_DAY2,
        at=AcceptedCoordinate.from_internal(coord_current),
    ).verdict
    assert (curr_v30_day2.verdict, curr_v30_day2.currency) == ("supported", "current")
    _assert_shared_expiration(
        curr_v30_day2,
        shared_capture_digest=shared_capture_digest,
        expected_expires_at=exp_30day,
    )

    curr_atts_1 = active_claim_evidence_attachments(instance, coord_current, claim_1day_id)
    curr_v1_day2 = service_evaluate_playbill_claim_verdict(
        instance,
        claim_identity=claim_1day_id,
        evaluation_time=T_DAY2,
        at=AcceptedCoordinate.from_internal(coord_current),
    ).verdict
    if expect_1day_settled:
        assert curr_atts_1 == ()
        assert (curr_v1_day2.verdict, curr_v1_day2.currency) == ("supported", "current")
        _assert_shared_expiration(
            curr_v1_day2,
            shared_capture_digest=shared_capture_digest,
            expected_expires_at=None,
        )
    else:
        assert [p for p, _a in curr_atts_1] == [att_1day_path]
        assert curr_atts_1[0][1].backing.capture_digests == (shared_capture_digest,)
        assert (curr_v1_day2.verdict, curr_v1_day2.currency) == ("stale_evidence", "stale")
        _assert_shared_expiration(
            curr_v1_day2,
            shared_capture_digest=shared_capture_digest,
            expected_expires_at=exp_1day,
        )


def _build_shared_evidence_world(tmp_path: Path) -> SharedEvidenceWorld:
    """Create a governed world with 1-day, 30-day, and accumulate Claims sharing one Capture."""

    instance, owner, base_proc, root, policy = fixtures._world(tmp_path, accept_procedure=False)

    def_1day, contracts = delivery_definition(
        base_proc,
        subject_kind=SUBJECT_KIND,
        subject_id=SUBJECT_ID,
        predicates=(PRED_1DAY,),
        node_id="settle",
        records="/",
    )
    proc_1day = base_proc.model_copy(
        update={
            "definition": def_1day,
            "definition_digest": compute_procedure_definition_digest(def_1day).tagged,
        }
    )
    line_1day = fixtures._served_line(instance, proc_1day, policy).model_copy(
        update={"max_authority": "settle"}
    )
    line_1day_propose = line_1day.model_copy(
        update={
            "identity": ArtifactIdentity(kind="Line", name="security.daily-propose-line"),
            "max_authority": "propose",
        }
    )

    def_seed_raw, _ = delivery_definition(
        base_proc,
        subject_kind=SUBJECT_KIND,
        subject_id=SUBJECT_ID,
        predicates=(PRED_30DAY, PRED_ACCUM),
        node_id="settle",
        records="/",
    )
    def_seed = def_seed_raw.model_copy(update={"name": "osv-advisory-seed"})
    proc_seed = base_proc.model_copy(
        update={
            "identity": ArtifactIdentity(kind="Procedure", name="osv-advisory-seed"),
            "definition": def_seed,
            "definition_digest": compute_procedure_definition_digest(def_seed).tagged,
        }
    )
    line_seed = fixtures._served_line(instance, proc_seed, policy).model_copy(
        update={
            "identity": ArtifactIdentity(kind="Line", name="security.seed-line"),
            "max_authority": "settle",
        }
    )
    line_seed_propose = line_seed.model_copy(
        update={
            "identity": ArtifactIdentity(kind="Line", name="security.seed-propose-line"),
            "max_authority": "propose",
        }
    )

    ct_1day = _fresh_claim_type(PRED_1DAY, stale_days=1, revision_evidence="replace")
    ct_30day = _fresh_claim_type(PRED_30DAY, stale_days=30, revision_evidence="replace")
    ct_accum = _fresh_claim_type(
        PRED_ACCUM, stale_days=1, revision_evidence="accumulate", with_inverse=True
    )
    query = _condition(only_subject=None, require_claim=False)

    mandate_1day = procedure_mandate(
        "settle-1day",
        line=ArtifactPin(
            role="line",
            target=line_1day.identity,
            artifact_digest=line_spec_digest(line_1day).tagged,
        ),
        grants="settle",
        valid_from=datetime(2020, 1, 1, tzinfo=UTC),
        expires_at=datetime(2099, 1, 1, tzinfo=UTC),
        scope=(
            MandateClaimScope(
                claim_type=ArtifactPin(
                    role="claim-type",
                    target=ct_1day.identity,
                    artifact_digest=claim_type_digest(ct_1day).tagged,
                ),
                changes=scope_changes("create", "revise", basis=("extracted",)),
            ),
        ),
        condition=MandateCondition(
            query=ArtifactPin(
                role="condition-query",
                target=query.identity,
                artifact_digest=query_definition_digest(query).tagged,
            ),
            binding_parameter="advisory_id",
            required_fields=("id",),
            fallback="refuse",
        ),
    )
    mandate_seed = procedure_mandate(
        "settle-seed",
        line=ArtifactPin(
            role="line",
            target=line_seed.identity,
            artifact_digest=line_spec_digest(line_seed).tagged,
        ),
        grants="settle",
        valid_from=datetime(2020, 1, 1, tzinfo=UTC),
        expires_at=datetime(2099, 1, 1, tzinfo=UTC),
        scope=(
            MandateClaimScope(
                claim_type=ArtifactPin(
                    role="claim-type",
                    target=ct_accum.identity,
                    artifact_digest=claim_type_digest(ct_accum).tagged,
                ),
                changes=scope_changes("create", "revise", basis=("extracted",)),
            ),
            MandateClaimScope(
                claim_type=ArtifactPin(
                    role="claim-type",
                    target=ct_30day.identity,
                    artifact_digest=claim_type_digest(ct_30day).tagged,
                ),
                changes=scope_changes("create", "revise", basis=("extracted",)),
            ),
        ),
        condition=MandateCondition(
            query=ArtifactPin(
                role="condition-query",
                target=query.identity,
                artifact_digest=query_definition_digest(query).tagged,
            ),
            binding_parameter="advisory_id",
            required_fields=("id",),
            fallback="refuse",
        ),
    )
    propose_1day = procedure_mandate(
        "propose-1day",
        line=ArtifactPin(
            role="line",
            target=line_1day_propose.identity,
            artifact_digest=line_spec_digest(line_1day_propose).tagged,
        ),
        grants="propose",
        valid_from=datetime(2020, 1, 1, tzinfo=UTC),
        expires_at=datetime(2099, 1, 1, tzinfo=UTC),
    )
    propose_seed = procedure_mandate(
        "propose-seed",
        line=ArtifactPin(
            role="line",
            target=line_seed_propose.identity,
            artifact_digest=line_spec_digest(line_seed_propose).tagged,
        ),
        grants="propose",
        valid_from=datetime(2020, 1, 1, tzinfo=UTC),
        expires_at=datetime(2099, 1, 1, tzinfo=UTC),
    )

    members: dict[str, bytes] = {
        **procedure_members(proc_1day),
        **procedure_members(proc_seed),
        line_spec_path(line_1day.identity.name): render_line_spec(line_1day),
        line_spec_path(line_1day_propose.identity.name): render_line_spec(line_1day_propose),
        line_spec_path(line_seed.identity.name): render_line_spec(line_seed),
        line_spec_path(line_seed_propose.identity.name): render_line_spec(line_seed_propose),
        claim_type_path(ct_1day.predicate): render_claim_type(ct_1day),
        claim_type_path(ct_30day.predicate): render_claim_type(ct_30day),
        claim_type_path(ct_accum.predicate): render_claim_type(ct_accum),
        subject_path(SUBJECT_KIND, SUBJECT_ID): render_subject(_subject()),
        query_definition_path(query.identity.name): render_query_definition(query),
        procedure_mandate_path(mandate_1day.identity.name): render_procedure_mandate(mandate_1day),
        procedure_mandate_path(mandate_seed.identity.name): render_procedure_mandate(mandate_seed),
        procedure_mandate_path(propose_1day.identity.name): render_procedure_mandate(propose_1day),
        procedure_mandate_path(propose_seed.identity.name): render_procedure_mandate(propose_seed),
        **contract_files(*contracts),
    }
    fixtures._accept_more(instance, owner, members, name="shared-evidence-world")

    # Day 0: settle initial 1-day, 30-day, and accumulate Claims with real Line runs.
    # Each Claim acquires an inline workspace-file citation (giving 30-day and accumulate
    # a compatible surviving held citation under the same CaptureContract/role/origin).
    (root / fixtures.RELATIVE_PATH).write_bytes(fixtures.canonical_bytes({"severity": "low"}))
    seed_1day = _run_line(instance, root, line_1day, now=T0)
    assert seed_1day.status == "succeeded", seed_1day.terminal
    egress_1day = _egress(seed_1day)
    assert egress_1day.settle_outcome == "settled"
    (claim_1day_path,) = egress_1day.target_paths

    (root / fixtures.RELATIVE_PATH).write_bytes(
        fixtures.canonical_bytes({"batch": "seed-30", "severity": "low"})
    )
    seed_other = _run_line(instance, root, line_seed, now=T0)
    assert seed_other.status == "succeeded", seed_other.terminal
    egress_other = _egress(seed_other)
    assert egress_other.settle_outcome == "settled"
    head_seeded = instance.accepted_coordinate()
    seeded_tree = instance.tree_at(head_seeded.git_oid)
    claim_30day_path = ""
    claim_accum_path = ""
    for p in egress_other.target_paths:
        pred = parse_claim(seeded_tree[p], path=p).statement.predicate
        if pred == PRED_30DAY:
            claim_30day_path = p
        elif pred == PRED_ACCUM:
            claim_accum_path = p
    assert claim_30day_path and claim_accum_path

    # Produce ONE shared Capture with full daemon production proof via a real propose Line run
    # (max_authority="propose" leaves main unchanged while landing the real Capture in CAS).
    (root / fixtures.RELATIVE_PATH).write_bytes(
        fixtures.canonical_bytes({"batch": "shared-evidence", "severity": "medium"})
    )
    shared_run = _run_line(instance, root, line_1day_propose, now=T_SHARED)
    assert shared_run.status == "succeeded", shared_run.terminal
    shared_egress = _egress(shared_run)
    assert shared_egress.settle_outcome == "proposed"
    shared_eval = instance.proposal_evidence().read_evaluation(shared_egress.proposal_id)
    assert shared_eval.evaluated_tree_oid is not None
    shared_prop_tree = instance.proposal_tree(
        shared_eval.evaluated_tree_oid, proposal_id=shared_egress.proposal_id
    )
    shared_claim = parse_claim(shared_prop_tree[claim_1day_path], path=claim_1day_path)
    (shared_capture_digest,) = shared_claim.backing.capture_digests
    provenance_pins = tuple(
        pin
        for pin in shared_claim.pins
        if pin.role in {"capture-contract", "provider", "procedure", "line"}
    )

    shared_envelope_bytes = instance.body_store().read(shared_capture_digest, access=ACCESS)
    shared_envelope = parse_capture_envelope(shared_envelope_bytes)
    assert shared_envelope.source_effective_time is None
    assert shared_envelope.commitment.materialization in {"cas", "ledger"}
    shared_body_digest = shared_envelope.commitment.digest
    shared_cas_body_bytes = instance.body_store().read(shared_body_digest, access=ACCESS)

    # Attach the EXACT SAME shared Capture via separate governed ClaimEvidenceAttachments
    # on 1-day, 30-day, and accumulate Claims.
    coord_before_attachments = instance.accepted_coordinate()
    tree_attach = dict(instance.tree_at(coord_before_attachments.git_oid))
    att_1day_path, att_1day = _build_attachment(
        tree_attach[claim_1day_path],
        claim_member_path=claim_1day_path,
        capture_digest=shared_capture_digest,
        provenance_pins=provenance_pins,
        source_mappings=shared_claim.backing.source_mappings,
    )
    att_30day_path, att_30day = _build_attachment(
        tree_attach[claim_30day_path],
        claim_member_path=claim_30day_path,
        capture_digest=shared_capture_digest,
        provenance_pins=provenance_pins,
        source_mappings=shared_claim.backing.source_mappings,
    )
    att_accum_path, att_accum = _build_attachment(
        tree_attach[claim_accum_path],
        claim_member_path=claim_accum_path,
        capture_digest=shared_capture_digest,
        provenance_pins=provenance_pins,
        source_mappings=shared_claim.backing.source_mappings,
    )
    tree_attach[att_1day_path] = render_claim_evidence(att_1day)
    tree_attach[att_30day_path] = render_claim_evidence(att_30day)
    tree_attach[att_accum_path] = render_claim_evidence(att_accum)
    sub_attach = instance.proposal_service().submit(
        actor=OWNER_ACTOR,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/attach-shared-capture",
            proposed_base_oid=coord_before_attachments.git_oid,
        ),
        candidate_tree=tree_attach,
        timestamp=canonical_candidate_timestamp(T_ATTACH),
    )
    assert sub_attach.candidate is not None, sub_attach.evaluation
    service_activate_playbill_proposal(
        instance, proposal_id=sub_attach.admission.proposal_id, activated_by=OWNER_ACTOR.actor_id
    )

    coord_before = instance.accepted_coordinate()
    claim_1day_id = parse_claim(
        tree_attach[claim_1day_path], path=claim_1day_path
    ).identity.qualified
    claim_30day_id = parse_claim(
        tree_attach[claim_30day_path], path=claim_30day_path
    ).identity.qualified
    claim_accum_id = parse_claim(
        tree_attach[claim_accum_path], path=claim_accum_path
    ).identity.qualified

    admission_1day, request_1day = _run_admission_and_request(instance, seed_1day.run_id)
    admission_seed, request_seed = _run_admission_and_request(instance, seed_other.run_id)

    return SharedEvidenceWorld(
        instance=instance,
        root=root,
        owner=owner,
        line_1day=line_1day,
        line_1day_propose=line_1day_propose,
        line_seed=line_seed,
        line_seed_propose=line_seed_propose,
        admission_1day=admission_1day,
        request_1day=request_1day,
        admission_seed=admission_seed,
        request_seed=request_seed,
        mandate_1day=mandate_1day,
        mandate_1day_digest=procedure_mandate_digest(mandate_1day).tagged,
        mandate_seed=mandate_seed,
        mandate_seed_digest=procedure_mandate_digest(mandate_seed).tagged,
        claim_1day_id=claim_1day_id,
        claim_30day_id=claim_30day_id,
        claim_accum_id=claim_accum_id,
        claim_1day_path=claim_1day_path,
        claim_30day_path=claim_30day_path,
        claim_accum_path=claim_accum_path,
        att_1day_path=att_1day_path,
        att_30day_path=att_30day_path,
        att_accum_path=att_accum_path,
        shared_capture_digest=shared_capture_digest,
        shared_envelope_bytes=shared_envelope_bytes,
        shared_body_digest=shared_body_digest,
        shared_cas_body_bytes=shared_cas_body_bytes,
        coord_before=coord_before,
        coord_before_attachments=coord_before_attachments,
    )


def _evaluate_delegated(
    world: SharedEvidenceWorld,
    candidate_tree: dict[str, bytes],
    *,
    mandate_digest: str | None,
    timestamp: datetime = T_DAY2,
) -> Any:
    current = world.instance.accepted_coordinate()
    base = world.instance.tree_at(current.git_oid)
    service = world.instance.proposal_service()
    return evaluate_proposal_tree(
        base_tree=base,
        current_tree=base,
        proposed_tree=candidate_tree,
        current=current,
        bodies=world.instance.body_store(),
        timestamp=canonical_candidate_timestamp(timestamp),
        rebased=False,
        actor_id=OWNER_ACTOR.actor_id,
        producer_receipt_resolver=service.producer_receipt_resolver,
        historical_artifact_provider=service.historical_artifact_provider,
        query_facts_provider=lambda coord, *, predicates=None, subject_kinds=None: (
            world.instance._accepted_query_facts(
                world.instance, coord, predicates=predicates, subject_kinds=subject_kinds
            )
        ),
        claim_evidence_paths_provider=service.claim_evidence_paths_provider,
        delegated_mandate_digest=mandate_digest,
    )


def _line_proposed_tree(
    world: SharedEvidenceWorld,
    *,
    line: LineSpec,
    payload: dict[str, object],
    now: datetime,
) -> tuple[dict[str, bytes], Any, Any]:
    """Run a real propose-capped Line so main stays unchanged and return its lowered tree."""

    (world.root / fixtures.RELATIVE_PATH).write_bytes(fixtures.canonical_bytes(payload))
    state = _run_line(world.instance, world.root, line, now=now)
    assert state.status == "succeeded", state.terminal
    receipt = _egress(state)
    assert receipt.settle_outcome == "proposed"
    evaluation = world.instance.proposal_evidence().read_evaluation(receipt.proposal_id)
    assert evaluation.evaluated_tree_oid is not None
    tree = dict(
        world.instance.proposal_tree(evaluation.evaluated_tree_oid, proposal_id=receipt.proposal_id)
    )
    return tree, receipt, state


def _assert_require_mandate_refuses_namespace(
    *,
    mandate: ProcedureMandate,
    mandate_digest: str,
    admission: ProcedureRunAdmission,
    base_request: TerminalEgressRequestV2,
    scope: tuple[str, ...],
    base_tree: dict[str, bytes],
    candidate_tree: dict[str, bytes],
) -> None:
    """Confirm require_procedure_mandate refuses unproved claim-evidence paths at the door."""

    request = base_request.model_copy(
        update={
            "target_paths": scope,
            "procedure_mandate_digest": mandate_digest,
        }
    )
    with pytest.raises(TerminalAuthorityRefusal) as exc_info:
        require_procedure_mandate(
            request,
            admission=admission,
            accepted_mandates={mandate_digest: mandate},
            current_tree=base_tree,
            candidate_tree=candidate_tree,
        )
    assert "procedure_mandate_namespace_mismatch" in exc_info.value.codes


def test_case_a_real_line_settles_required_attachment_retirement_and_preserves_shared_capture(
    tmp_path: Path,
) -> None:
    """Case A: independent Day-2 freshness; real Line settles 1-day Claim + required retirement."""

    world = _build_shared_evidence_world(tmp_path)
    base_tree = dict(world.instance.tree_at(world.coord_before.git_oid))
    orig_30day_claim_bytes = base_tree[world.claim_30day_path]
    orig_30day_att_bytes = base_tree[world.att_30day_path]
    orig_1day_att = parse_claim_evidence(base_tree[world.att_1day_path], path=world.att_1day_path)

    # Independent freshness at simulated Day 2 (replay available, no source expiry):
    # ONLY 1-day Claim is stale; 30-day Claim remains current on the exact same shared Capture.
    _assert_shared_capture_intact(world)
    _assert_coordinate_readback(
        world.instance,
        coord_before=world.coord_before,
        coord_current=world.coord_before,
        claim_1day_id=world.claim_1day_id,
        claim_30day_id=world.claim_30day_id,
        att_1day_path=world.att_1day_path,
        att_30day_path=world.att_30day_path,
        shared_capture_digest=world.shared_capture_digest,
        expect_1day_settled=False,
    )

    # Real governed Line run at Day 2 revising the 1-day Claim ("low" -> "critical").
    (world.root / fixtures.RELATIVE_PATH).write_bytes(
        fixtures.canonical_bytes({"batch": "day2-refresh", "severity": "critical"})
    )
    state = _run_line(world.instance, world.root, world.line_1day, now=T_DAY2)
    assert state.status == "succeeded", state.terminal
    receipt = _egress(state)
    assert (receipt.kind, receipt.verdict, receipt.settle_outcome) == (
        "claims",
        "delivered",
        "settled",
    )
    assert set(receipt.target_paths) == {world.claim_1day_path, world.att_1day_path}

    head_after = world.instance.accepted_coordinate()
    assert head_after != world.coord_before
    assert receipt.accepted_git_oid == head_after.git_oid
    record = world.instance.accepted_history()[-1].record
    assert record is not None and record.approvals == ()
    assert record.mandate_digest == world.mandate_1day_digest

    # Verify 1-day Claim updated and its old attachment retired with exact predecessor digest.
    after_tree = dict(world.instance.tree_at(head_after.git_oid))
    updated_1day = parse_claim(after_tree[world.claim_1day_path], path=world.claim_1day_path)
    assert updated_1day.lifecycle.state == "live"
    assert isinstance(updated_1day.statement.object, LiteralClaimObject)
    assert updated_1day.statement.object.value == "critical"

    retired_1day_att = parse_claim_evidence(
        after_tree[world.att_1day_path], path=world.att_1day_path
    )
    assert retired_1day_att.lifecycle.state == "retired"
    assert (
        retired_1day_att.lifecycle.predecessor_digest == claim_evidence_digest(orig_1day_att).tagged
    )

    # Verify 30-day Claim, its live attachment, and shared Capture envelope & CAS bytes unchanged.
    assert after_tree[world.claim_30day_path] == orig_30day_claim_bytes
    assert after_tree[world.att_30day_path] == orig_30day_att_bytes
    _assert_shared_capture_intact(world)

    # Verify evidence readback at BOTH current and previous historical coordinates.
    _assert_coordinate_readback(
        world.instance,
        coord_before=world.coord_before,
        coord_current=head_after,
        claim_1day_id=world.claim_1day_id,
        claim_30day_id=world.claim_30day_id,
        att_1day_path=world.att_1day_path,
        att_30day_path=world.att_30day_path,
        shared_capture_digest=world.shared_capture_digest,
        expect_1day_settled=True,
    )

    # Verify full cold replay from genesis reproduces the delegated settlement bit-for-bit.
    world.instance.settled_workspace_advertisement()
    shutil.rmtree(world.instance.root / "projections")
    (world.instance.root / "projections").mkdir()
    shutil.rmtree(world.instance._checkpoint_directory(world.instance.root))
    reopened = PlaybillInstance.open(world.instance.root, trust_root=world.instance.trust_root)
    assert reopened.accepted_coordinate() == head_after
    _assert_coordinate_readback(
        reopened,
        coord_before=world.coord_before,
        coord_current=head_after,
        claim_1day_id=world.claim_1day_id,
        claim_30day_id=world.claim_30day_id,
        att_1day_path=world.att_1day_path,
        att_30day_path=world.att_30day_path,
        shared_capture_digest=world.shared_capture_digest,
        expect_1day_settled=True,
    )


def test_case_b_augmented_retirement_including_held_citation_rebind_refuses_atomically(
    tmp_path: Path,
) -> None:
    """Case B: retiring 30-day Claim's attachment alongside 1-day replacement refuses atomically,
    EVEN WHEN the 30-day attachment retirement independently qualifies as a held-citation rebind."""

    world = _build_shared_evidence_world(tmp_path)
    base_tree = dict(world.instance.tree_at(world.coord_before.git_oid))
    orig_1day_claim = base_tree[world.claim_1day_path]
    orig_1day_att = base_tree[world.att_1day_path]
    orig_30day_claim = base_tree[world.claim_30day_path]
    orig_30day_att = base_tree[world.att_30day_path]

    retired_30day_bytes = _retire_attachment(orig_30day_att, att_path=world.att_30day_path)

    # First PROVE retiring the 30-day attachment is semantically valid under separate authority
    # as a held-citation rebind (because 30-day Claim also holds its compatible inline citation).
    rebind_only_tree = {**base_tree, world.att_30day_path: retired_30day_bytes}
    semantic_only = _evaluate_delegated(world, rebind_only_tree, mandate_digest=None)
    assert semantic_only.candidate is not None, semantic_only.diagnostics
    assert semantic_only.diagnostics == ()

    # Obtain the genuine Line-lowered 1-day replacement tree (real Procedure extracted receipt).
    replacement_tree, receipt, _state = _line_proposed_tree(
        world,
        line=world.line_1day_propose,
        payload={"batch": "day2-case-b", "severity": "critical"},
        now=T_DAY2,
    )
    assert set(receipt.target_paths) == {world.claim_1day_path, world.att_1day_path}
    assert world.instance.accepted_coordinate() == world.coord_before

    # Control: un-augmented 1-day replacement passes delegated authority and mandate gate.
    control = _evaluate_delegated(world, replacement_tree, mandate_digest=world.mandate_1day_digest)
    assert control.candidate is not None, control.diagnostics
    assert control.diagnostics == ()
    assert (
        require_procedure_mandate(
            world.request_1day.model_copy(
                update={
                    "target_paths": tuple(sorted((world.claim_1day_path, world.att_1day_path))),
                    "procedure_mandate_digest": world.mandate_1day_digest,
                }
            ),
            admission=world.admission_1day,
            accepted_mandates={world.mandate_1day_digest: world.mandate_1day},
            current_tree=base_tree,
            candidate_tree=replacement_tree,
        )
        == world.mandate_1day
    )

    # Augment with the 30-day attachment retirement (which passes member law as a held rebind!).
    augmented_tree = {**replacement_tree, world.att_30day_path: retired_30day_bytes}
    augmented_scope = tuple(
        sorted((world.claim_1day_path, world.att_1day_path, world.att_30day_path))
    )

    # Verify the augmented candidate passes member law under ordinary authority (no mandate),
    # isolating delegated-authority enforcement as the exact gate refusing it.
    ordinary_eval = _evaluate_delegated(world, augmented_tree, mandate_digest=None)
    assert ordinary_eval.candidate is not None, ordinary_eval.diagnostics
    assert ordinary_eval.diagnostics == ()

    # Delegated evaluation MUST refuse the ENTIRE change atomically naming the 30-day attachment.
    refused = _evaluate_delegated(world, augmented_tree, mandate_digest=world.mandate_1day_digest)
    assert refused.candidate is None
    assert len(refused.diagnostics) == 1
    assert refused.diagnostics[0].code == "cruxible.settle.scope_uncovered"
    assert world.att_30day_path in refused.diagnostics[0].message

    # settle_scope_gaps MUST return None (not treat as a benign outside_scope fallback).
    assert (
        settle_scope_gaps(
            world.mandate_1day,
            scope=augmented_scope,
            current_tree=base_tree,
            candidate_tree=augmented_tree,
            evaluated_at=T_DAY2,
        )
        is None
    )

    # Snapshot ALL durable state (accepted coordinate, refs/proposals/*, exhaust files)
    # BEFORE exercising production terminal selection and delivery on the augmented change.
    durable_before = _durable_state_snapshot(world.instance)

    # Control: production select_settle_mandate picks mandate_1day for the un-augmented change.
    control_selection = select_settle_mandate(
        world.request_1day.model_copy(
            update={
                "target_paths": tuple(sorted((world.claim_1day_path, world.att_1day_path))),
                "prepared_at": T_DAY2,
            }
        ),
        admission=world.admission_1day,
        accepted_mandates={world.mandate_1day_digest: world.mandate_1day},
        target_paths=tuple(sorted((world.claim_1day_path, world.att_1day_path))),
        base_tree=base_tree,
        candidate_tree=replacement_tree,
    )
    assert control_selection.digest == world.mandate_1day_digest
    assert control_selection.outside_scope == ()

    # Production select_settle_mandate MUST refuse the augmented candidate AND preserve the exact
    # failed attachment path and compiler proof reason (never discard into a generic refusal).
    with pytest.raises(ProposalDeliveryRefused) as sel_exc:
        select_settle_mandate(
            world.request_1day.model_copy(
                update={"target_paths": augmented_scope, "prepared_at": T_DAY2}
            ),
            admission=world.admission_1day,
            accepted_mandates={world.mandate_1day_digest: world.mandate_1day},
            target_paths=augmented_scope,
            base_tree=base_tree,
            candidate_tree=augmented_tree,
        )
    assert sel_exc.value.code == "settle_mandate_missing"
    assert world.att_30day_path in str(sel_exc.value)
    uncovered = sel_exc.value.details.get("uncovered_attachments")
    assert isinstance(uncovered, list) and len(uncovered) == 1
    assert uncovered[0]["path"] == world.att_30day_path
    assert uncovered[0]["owner_claim_path"] == world.claim_30day_path
    assert world.att_30day_path in str(uncovered[0]["reason"])

    # Production ProposalTerminalAdapter.submit refuses atomically BEFORE ProposalService can write
    # any proposal ref, admission evidence, or commit bytes.
    adapter = ProposalTerminalAdapter(
        service=world.instance.proposal_service(),
        bind_projection=world.instance.bind_accepted_projection,
    )
    with pytest.raises(TerminalAuthorityRefusal) as adapter_exc:
        adapter.submit(
            request=world.request_1day.model_copy(
                update={
                    "target_paths": augmented_scope,
                    "procedure_mandate_digest": world.mandate_1day_digest,
                }
            ),
            admission=world.admission_1day,
            candidate_tree=augmented_tree,
            accepted_mandates={world.mandate_1day_digest: world.mandate_1day},
            base_tree=base_tree,
            changed_paths=augmented_scope,
            settle_submission=ProposalSettleSubmission(
                mode="delegated", mandate_digest=world.mandate_1day_digest
            ),
        )
    assert "procedure_mandate_namespace_mismatch" in adapter_exc.value.codes

    # Zero durable effects: accepted coordinate, refs/proposals/*, exhaust admissions/files,
    # both Claims, both attachments, and shared Capture are bit-for-bit identical.
    assert _durable_state_snapshot(world.instance) == durable_before
    assert world.instance.accepted_coordinate() == world.coord_before
    head_tree = dict(world.instance.tree_at(world.coord_before.git_oid))
    assert head_tree[world.claim_1day_path] == orig_1day_claim
    assert head_tree[world.att_1day_path] == orig_1day_att
    assert head_tree[world.claim_30day_path] == orig_30day_claim
    assert head_tree[world.att_30day_path] == orig_30day_att
    _assert_shared_capture_intact(world)
    _assert_coordinate_readback(
        world.instance,
        coord_before=world.coord_before,
        coord_current=world.coord_before,
        claim_1day_id=world.claim_1day_id,
        claim_30day_id=world.claim_30day_id,
        att_1day_path=world.att_1day_path,
        att_30day_path=world.att_30day_path,
        shared_capture_digest=world.shared_capture_digest,
        expect_1day_settled=False,
    )


def test_case_c_standalone_optional_accumulate_and_mismatched_retirements_refuse_atomically(
    tmp_path: Path,
) -> None:
    """Case C: standalone, optional (accumulate / same-statement), new-attachment, mutated,
    and mismatched predecessor/owner/slot retirements all refuse atomically with zero effects."""

    world = _build_shared_evidence_world(tmp_path)
    base_tree = dict(world.instance.tree_at(world.coord_before.git_oid))
    retired_1day_bytes = _retire_attachment(
        base_tree[world.att_1day_path], att_path=world.att_1day_path
    )
    retired_accum_bytes = _retire_attachment(
        base_tree[world.att_accum_path], att_path=world.att_accum_path
    )

    # Obtain genuine Line-lowered replacements for 1-day (replace) and seed (30-day + accumulate).
    replace_1day_tree, _r1, _s1 = _line_proposed_tree(
        world,
        line=world.line_1day_propose,
        payload={"batch": "day2-case-c-1day", "severity": "critical"},
        now=T_DAY2,
    )
    accum_tree, seed_receipt, _s2 = _line_proposed_tree(
        world,
        line=world.line_seed_propose,
        payload={"batch": "day2-case-c-accum", "severity": "critical"},
        now=T_DAY2,
    )
    # Note: line_seed updates 30-day (replace, retires att_30day) AND accumulate (keeps att_accum!).
    assert world.att_30day_path in seed_receipt.target_paths
    assert world.att_accum_path not in seed_receipt.target_paths
    assert world.instance.accepted_coordinate() == world.coord_before

    durable_before_c = _durable_state_snapshot(world.instance)
    adapter = ProposalTerminalAdapter(
        service=world.instance.proposal_service(),
        bind_projection=world.instance.bind_accepted_projection,
    )

    def _assert_atomic_refusal(
        *,
        candidate_tree: dict[str, bytes],
        scope: tuple[str, ...],
        mandate: ProcedureMandate,
        mandate_digest: str,
        admission: ProcedureRunAdmission,
        base_request: TerminalEgressRequestV2,
        expected_path_in_message: str,
        check_evaluate_tree: bool = True,
    ) -> None:
        issues = delegated_authority_issues(
            mandate_digest=mandate_digest,
            scope=scope,
            current_tree=base_tree,
            candidate_tree=candidate_tree,
            current=world.coord_before,
            timestamp=canonical_candidate_timestamp(T_DAY2),
            facts=lambda predicates, subject_kinds: world.instance._accepted_query_facts(
                world.instance,
                world.coord_before,
                predicates=predicates,
                subject_kinds=subject_kinds,
            ),
            mandate_name=mandate.identity.name,
        )
        assert any(
            code == "cruxible.settle.scope_uncovered" and expected_path_in_message in msg
            for code, msg in issues
        ), issues
        assert (
            settle_scope_gaps(
                mandate,
                scope=scope,
                current_tree=base_tree,
                candidate_tree=candidate_tree,
                evaluated_at=T_DAY2,
            )
            is None
        )
        with pytest.raises(ProposalDeliveryRefused) as sel_exc:
            select_settle_mandate(
                base_request.model_copy(update={"target_paths": scope, "prepared_at": T_DAY2}),
                admission=admission,
                accepted_mandates={mandate_digest: mandate},
                target_paths=scope,
                base_tree=base_tree,
                candidate_tree=candidate_tree,
            )
        assert sel_exc.value.code == "settle_mandate_missing"
        assert expected_path_in_message in str(sel_exc.value)
        uncovered = sel_exc.value.details.get("uncovered_attachments")
        assert isinstance(uncovered, list)
        matched = [item for item in uncovered if item["path"] == expected_path_in_message]
        assert len(matched) == 1, sel_exc.value.details
        assert matched[0]["reason"] and expected_path_in_message in str(matched[0]["reason"])
        if expected_path_in_message in base_tree:
            expected_owner = parse_claim_evidence(
                base_tree[expected_path_in_message], path=expected_path_in_message
            ).claim.name
            assert matched[0]["owner_claim_path"] == (
                f"claims/{expected_owner[4:6]}/{expected_owner}.json"
            )
        with pytest.raises(TerminalAuthorityRefusal) as adapter_exc:
            adapter.submit(
                request=base_request.model_copy(
                    update={
                        "target_paths": scope,
                        "procedure_mandate_digest": mandate_digest,
                    }
                ),
                admission=admission,
                candidate_tree=candidate_tree,
                accepted_mandates={mandate_digest: mandate},
                base_tree=base_tree,
                changed_paths=scope,
                settle_submission=ProposalSettleSubmission(
                    mode="delegated", mandate_digest=mandate_digest
                ),
            )
        assert "procedure_mandate_namespace_mismatch" in adapter_exc.value.codes
        if check_evaluate_tree:
            evaluated = _evaluate_delegated(world, candidate_tree, mandate_digest=mandate_digest)
            assert evaluated.candidate is None
            assert any(
                d.code == "cruxible.settle.scope_uncovered"
                and expected_path_in_message in d.message
                for d in evaluated.diagnostics
            ), evaluated.diagnostics
        assert _durable_state_snapshot(world.instance) == durable_before_c

    # C1: Standalone attachment retirement (even though 1-day Claim holds compatible inline
    # citation so retiring att_1day passes evaluate_claim_evidence_law as a held rebind!).
    c1_tree = {**base_tree, world.att_1day_path: retired_1day_bytes}
    c1_ordinary = _evaluate_delegated(world, c1_tree, mandate_digest=None)
    assert c1_ordinary.candidate is not None, c1_ordinary.diagnostics
    _assert_atomic_refusal(
        candidate_tree=c1_tree,
        scope=(world.att_1day_path,),
        mandate=world.mandate_1day,
        mandate_digest=world.mandate_1day_digest,
        admission=world.admission_1day,
        base_request=world.request_1day,
        expected_path_in_message=world.att_1day_path,
    )

    # C2a: Optional attachment retirement under `accumulate` (value changed, same polarity).
    # First prove the extra retirement of att_accum passes semantic validation under owner authority
    # (held-citation rebind via accumulate Claim's surviving inline citation).
    c2a_tree = {**accum_tree, world.att_accum_path: retired_accum_bytes}
    c2a_scope = tuple(
        sorted(
            (
                world.claim_30day_path,
                world.att_30day_path,
                world.claim_accum_path,
                world.att_accum_path,
            )
        )
    )
    c2a_ordinary = _evaluate_delegated(world, c2a_tree, mandate_digest=None)
    assert c2a_ordinary.candidate is not None, c2a_ordinary.diagnostics
    _assert_atomic_refusal(
        candidate_tree=c2a_tree,
        scope=c2a_scope,
        mandate=world.mandate_seed,
        mandate_digest=world.mandate_seed_digest,
        admission=world.admission_seed,
        base_request=world.request_seed,
        expected_path_in_message=world.att_accum_path,
    )

    # C2b: Optional attachment retirement on a same-statement revision under `replace`.
    prev_1day = parse_claim(base_tree[world.claim_1day_path], path=world.claim_1day_path)
    cand_1day_replace = parse_claim(
        replace_1day_tree[world.claim_1day_path], path=world.claim_1day_path
    )
    same_stmt_1day = cand_1day_replace.model_copy(update={"statement": prev_1day.statement})
    c2b_tree = {
        **base_tree,
        world.claim_1day_path: render_claim(same_stmt_1day),
        world.att_1day_path: retired_1day_bytes,
    }
    _assert_atomic_refusal(
        candidate_tree=c2b_tree,
        scope=tuple(sorted((world.claim_1day_path, world.att_1day_path))),
        mandate=world.mandate_1day,
        mandate_digest=world.mandate_1day_digest,
        admission=world.admission_1day,
        base_request=world.request_1day,
        expected_path_in_message=world.att_1day_path,
        check_evaluate_tree=False,
    )

    # C3a: Mismatched attachment predecessor digest.
    orig_att_1day = parse_claim_evidence(base_tree[world.att_1day_path], path=world.att_1day_path)
    wrong_pred_att = orig_att_1day.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired",
                predecessor_digest="sha256:" + "f" * 64,
            )
        }
    )
    c3a_tree = {**replace_1day_tree, world.att_1day_path: render_claim_evidence(wrong_pred_att)}
    _assert_atomic_refusal(
        candidate_tree=c3a_tree,
        scope=tuple(sorted((world.claim_1day_path, world.att_1day_path))),
        mandate=world.mandate_1day,
        mandate_digest=world.mandate_1day_digest,
        admission=world.admission_1day,
        base_request=world.request_1day,
        expected_path_in_message=world.att_1day_path,
        check_evaluate_tree=False,
    )

    # C3b: Mutated attachment payload during retirement (pins altered).
    mutated_att = orig_att_1day.model_copy(
        update={
            "pins": (),
            "lifecycle": ArtifactLifecycle(
                state="retired",
                predecessor_digest=claim_evidence_digest(orig_att_1day).tagged,
            ),
        }
    )
    c3b_tree = {**replace_1day_tree, world.att_1day_path: render_claim_evidence(mutated_att)}
    _assert_atomic_refusal(
        candidate_tree=c3b_tree,
        scope=tuple(sorted((world.claim_1day_path, world.att_1day_path))),
        mandate=world.mandate_1day,
        mandate_digest=world.mandate_1day_digest,
        admission=world.admission_1day,
        base_request=world.request_1day,
        expected_path_in_message=world.att_1day_path,
        check_evaluate_tree=False,
    )

    # C3c: Moved Claim slot (qualifier altered) or mismatched Claim predecessor digest.
    moved_slot_claim = cand_1day_replace.model_copy(
        update={"statement": cand_1day_replace.statement.model_copy(update={"qualifier": "other"})}
    )
    c3c_slot_tree = {
        **replace_1day_tree,
        world.claim_1day_path: render_claim(moved_slot_claim),
    }
    _assert_atomic_refusal(
        candidate_tree=c3c_slot_tree,
        scope=tuple(sorted((world.claim_1day_path, world.att_1day_path))),
        mandate=world.mandate_1day,
        mandate_digest=world.mandate_1day_digest,
        admission=world.admission_1day,
        base_request=world.request_1day,
        expected_path_in_message=world.att_1day_path,
        check_evaluate_tree=False,
    )

    stale_claim = cand_1day_replace.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(state="live", predecessor_digest="sha256:" + "e" * 64)
        }
    )
    c3c_pred_tree = {
        **replace_1day_tree,
        world.claim_1day_path: render_claim(stale_claim),
    }
    _assert_atomic_refusal(
        candidate_tree=c3c_pred_tree,
        scope=tuple(sorted((world.claim_1day_path, world.att_1day_path))),
        mandate=world.mandate_1day,
        mandate_digest=world.mandate_1day_digest,
        admission=world.admission_1day,
        base_request=world.request_1day,
        expected_path_in_message=world.att_1day_path,
        check_evaluate_tree=False,
    )

    # C3d: New ClaimEvidenceAttachment creation alongside authorized Claim revision.
    new_capture_digest = cand_1day_replace.backing.capture_digests[0]
    new_att_path, new_att = _build_attachment(
        replace_1day_tree[world.claim_1day_path],
        claim_member_path=world.claim_1day_path,
        capture_digest=new_capture_digest,
        provenance_pins=orig_att_1day.pins,
    )
    c3d_tree = {**replace_1day_tree, new_att_path: render_claim_evidence(new_att)}
    _assert_atomic_refusal(
        candidate_tree=c3d_tree,
        scope=tuple(sorted((world.claim_1day_path, world.att_1day_path, new_att_path))),
        mandate=world.mandate_1day,
        mandate_digest=world.mandate_1day_digest,
        admission=world.admission_1day,
        base_request=world.request_1day,
        expected_path_in_message=new_att_path,
        check_evaluate_tree=False,
    )

    # C3e: Locally required attachment retirement of an UNAUTHORIZED ClaimType refuses atomically
    # (30-day Claim replacement + att_30day retirement evaluated under mandate_1day).
    c3e_tree = {
        **base_tree,
        world.claim_30day_path: accum_tree[world.claim_30day_path],
        world.att_30day_path: accum_tree[world.att_30day_path],
    }
    c3e_eval = _evaluate_delegated(world, c3e_tree, mandate_digest=world.mandate_1day_digest)
    assert c3e_eval.candidate is None
    assert any(
        d.code == "cruxible.settle.scope_uncovered" and PRED_30DAY in d.message
        for d in c3e_eval.diagnostics
    ), c3e_eval.diagnostics
    assert world.instance.accepted_coordinate() == world.coord_before

    # C4: No namespace-wide `claim-evidence/` exception in evaluate_procedure_mandate itself.
    direct_eval = evaluate_procedure_mandate(
        world.mandate_1day,
        ProcedureMandateInvocation(
            line_identity=world.line_1day.identity,
            line_artifact_digest=line_spec_digest(world.line_1day).tagged,
            requested_rung=3,
            target_paths=(world.att_1day_path, world.claim_1day_path),
            evaluation_time=T_DAY2,
            accepted_mandate_digest=world.mandate_1day_digest,
        ),
    )
    assert direct_eval.verdict == "refused"
    assert "procedure_mandate_namespace_mismatch" in direct_eval.refusal_codes

    # mandate_namespace_target_paths drops ONLY compiler-proved required retirements.
    proved_ns = mandate_namespace_target_paths(
        scope=tuple(sorted((world.claim_1day_path, world.att_1day_path))),
        current_tree=base_tree,
        candidate_tree=replace_1day_tree,
    )
    assert proved_ns == (world.claim_1day_path,)

    # Zero durable effects and intact current + historical readback after every Case C check.
    assert world.instance.accepted_coordinate() == world.coord_before
    _assert_shared_capture_intact(world)
    _assert_coordinate_readback(
        world.instance,
        coord_before=world.coord_before,
        coord_current=world.coord_before,
        claim_1day_id=world.claim_1day_id,
        claim_30day_id=world.claim_30day_id,
        att_1day_path=world.att_1day_path,
        att_30day_path=world.att_30day_path,
        shared_capture_digest=world.shared_capture_digest,
        expect_1day_settled=False,
    )


def test_polarity_flip_under_accumulate_proves_required_attachment_retirement(
    tmp_path: Path,
) -> None:
    """Under `accumulate`, a polarity flip (positive -> inverse) requires retiring attachments."""

    world = _build_shared_evidence_world(tmp_path)
    base_tree = dict(world.instance.tree_at(world.coord_before.git_oid))
    prev_accum = parse_claim(base_tree[world.claim_accum_path], path=world.claim_accum_path)
    flipped_accum = prev_accum.model_copy(
        update={
            "statement": prev_accum.statement.model_copy(update={"object": NoneClaimObject()}),
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_artifact_digest(prev_accum).tagged,
            ),
        }
    )
    candidate_tree = {
        **base_tree,
        world.claim_accum_path: render_claim(flipped_accum),
        world.att_accum_path: _retire_attachment(
            base_tree[world.att_accum_path], att_path=world.att_accum_path
        ),
    }
    scope = tuple(sorted((world.claim_accum_path, world.att_accum_path)))
    proof = prove_required_attachment_retirement(
        world.att_accum_path,
        scope=scope,
        current_tree=base_tree,
        candidate_tree=candidate_tree,
    )
    assert proof.required is True
    assert proof.owner_claim_path == world.claim_accum_path
    assert mandate_namespace_target_paths(
        scope=scope, current_tree=base_tree, candidate_tree=candidate_tree
    ) == (world.claim_accum_path,)


def test_serialized_backing_mutation_refused_in_member_law_and_authority_proof(
    tmp_path: Path,
) -> None:
    """Changing serialized backing bytes (e.g. equivalent UTC vs -05:00 offset on observed_at)
    must be rejected by BOTH the member law and delegated attachment retirement proof."""

    world = _build_shared_evidence_world(tmp_path)
    base_tree = dict(world.instance.tree_at(world.coord_before.git_oid))
    replace_1day_tree, _r1, _s1 = _line_proposed_tree(
        world,
        line=world.line_1day_propose,
        payload={"batch": "day2-offset-mutation", "severity": "critical"},
        now=T_DAY2,
    )
    durable_before = _durable_state_snapshot(world.instance)

    orig_att = parse_claim_evidence(base_tree[world.att_1day_path], path=world.att_1day_path)
    utc_observed = orig_att.backing.referent_context.observed_at
    shifted_observed = utc_observed.astimezone(timezone(timedelta(hours=-5)))
    assert shifted_observed == utc_observed
    mutated_att = orig_att.model_copy(
        update={
            "backing": orig_att.backing.model_copy(
                update={
                    "referent_context": orig_att.backing.referent_context.model_copy(
                        update={"observed_at": shifted_observed}
                    )
                }
            ),
            "lifecycle": ArtifactLifecycle(
                state="retired",
                predecessor_digest=claim_evidence_digest(orig_att).tagged,
            ),
        }
    )
    # Python equality sees equal datetimes, while canonical JSON bytes genuinely differ.
    assert mutated_att.backing == orig_att.backing
    normal_retired_bytes = _retire_attachment(
        base_tree[world.att_1day_path], att_path=world.att_1day_path
    )
    mutated_retired_bytes = render_claim_evidence(mutated_att)
    assert mutated_retired_bytes != normal_retired_bytes
    assert json.loads(mutated_retired_bytes)["backing"]["referent_context"]["observed_at"].endswith(
        "-05:00"
    )

    mutated_tree = {**replace_1day_tree, world.att_1day_path: mutated_retired_bytes}
    scope = tuple(sorted((world.claim_1day_path, world.att_1day_path)))

    # 1. Pure compiler proof refuses the serialized backing mutation and preserves owner_claim_path.
    proof = prove_required_attachment_retirement(
        world.att_1day_path,
        scope=scope,
        current_tree=base_tree,
        candidate_tree=mutated_tree,
    )
    assert proof.required is False
    assert proof.owner_claim_path == world.claim_1day_path
    assert "mutates fields" in proof.reason

    # 2. Member acceptance law refuses under ordinary authority too.
    ordinary_eval = _evaluate_delegated(world, mutated_tree, mandate_digest=None)
    assert ordinary_eval.candidate is None
    assert any(
        d.code == "cruxible.claim_evidence.retirement_mutated" for d in ordinary_eval.diagnostics
    ), ordinary_eval.diagnostics

    # 3. Delegated authority & mandate_coverage refuse.
    _cov_targets, cov_issues = mandate_coverage(
        world.mandate_1day,
        scope=scope,
        current_tree=base_tree,
        candidate_tree=mutated_tree,
        evaluated_at=T_DAY2,
    )
    assert any(
        code == "cruxible.settle.scope_uncovered" and world.att_1day_path in msg
        for code, msg in cov_issues
    ), cov_issues

    # 4. Production select_settle_mandate and ProposalTerminalAdapter refuse with zero effects.
    with pytest.raises(ProposalDeliveryRefused) as sel_exc:
        select_settle_mandate(
            world.request_1day.model_copy(update={"target_paths": scope, "prepared_at": T_DAY2}),
            admission=world.admission_1day,
            accepted_mandates={world.mandate_1day_digest: world.mandate_1day},
            target_paths=scope,
            base_tree=base_tree,
            candidate_tree=mutated_tree,
        )
    assert world.att_1day_path in str(sel_exc.value)
    uncovered_mut = sel_exc.value.details.get("uncovered_attachments")
    assert isinstance(uncovered_mut, list) and len(uncovered_mut) == 1
    assert uncovered_mut[0]["path"] == world.att_1day_path
    assert uncovered_mut[0]["owner_claim_path"] == world.claim_1day_path
    assert "mutates fields" in str(uncovered_mut[0]["reason"])
    adapter = ProposalTerminalAdapter(
        service=world.instance.proposal_service(),
        bind_projection=world.instance.bind_accepted_projection,
    )
    with pytest.raises(TerminalAuthorityRefusal) as adapter_exc:
        adapter.submit(
            request=world.request_1day.model_copy(
                update={
                    "target_paths": scope,
                    "procedure_mandate_digest": world.mandate_1day_digest,
                }
            ),
            admission=world.admission_1day,
            candidate_tree=mutated_tree,
            accepted_mandates={world.mandate_1day_digest: world.mandate_1day},
            base_tree=base_tree,
            changed_paths=scope,
            settle_submission=ProposalSettleSubmission(
                mode="delegated", mandate_digest=world.mandate_1day_digest
            ),
        )
    assert "procedure_mandate_namespace_mismatch" in adapter_exc.value.codes
    assert _durable_state_snapshot(world.instance) == durable_before
