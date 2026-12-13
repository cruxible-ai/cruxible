"""A cited Capture must be one a daemon run is recorded producing.

Any governed writer can store bytes in the CAS, so a Capture envelope is only
evidence when the journal names its exact digest: a ``produced_capture`` record
of the Source acquisition the run selected, or a delivered ``emit_capture``
terminal. These tests forge envelopes the way a writer could, cite them through
authoring submit, and check that the genuine Captures still cite at a cost that
does not grow with the journal.
"""

from __future__ import annotations

import itertools
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from cruxible_client.contracts._legacy.captures import (
    CaptureEnvelopeV1,
    CaptureRunCoordinateV1,
)
from cruxible_client.contracts.authoring.models import (
    ChangeSetAuthoringPayload,
    ClaimAuthoringPayload,
    ClaimDependencyDrafts,
    ExistingCaptureCitationSource,
    authoring_member_identity,
)
from cruxible_client.contracts.captures import (
    CaptureEnvelope,
    CaptureFormatError,
    CaptureProductionRecord,
    CaptureProductionUnproven,
    build_cas_capture,
    capture_contract_digest,
    capture_digest,
    parse_capture_envelope,
    render_capture_envelope,
    verify_capture,
)
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.errors import SettlementEvidenceUnproven
from cruxible_client.contracts.source_references import (
    CasSourceReference,
    EvidenceCommitment,
)
from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
from cruxible_core.authoring.lowering import lower_authoring
from cruxible_core.authoring.store import AuthoringIntentStore
from cruxible_core.exhaust import LocalJournalBackend, producer_receipts
from cruxible_core.exhaust.records import ProcedureJournalRecordDraftV1
from cruxible_core.procedures.egress import TerminalEgressReceiptV2
from cruxible_core.proposals.proposals import AuthenticatedActor, ProposalAdmissionRequest
from cruxible_core.runtime.instance import PlaybillInstance
from tests.core_support._p2b1_support import accepted_provider
from tests.support.capture_receipts import (
    admit_as_before_production_proof,
    admit_legacy_v1_citations,
)
from tests.test_authoring.p2b4_unit1.test_live_capture_consumers import (
    ProducedCaptures,
    run_capture_producers,
)
from tests.test_authoring.test_authoring_existing_capture import _activate
from tests.test_authoring.test_authoring_preflight import _working_payload

_ACTOR = AuthenticatedActor(actor_id="owner")
_READ = BodyAccessContext(principal_id="unit-test", can_read_body=True)
_minted = itertools.count(1)


def _coordinator(instance: PlaybillInstance) -> AuthoringIntentCoordinator:
    return AuthoringIntentCoordinator(
        instance=instance,
        store=AuthoringIntentStore(instance.root / instance.descriptor.storage.exhaust),
        claim_id_factory=lambda: f"CLM-{next(_minted):032x}",
    )


def _citing(capture: str, *, qualifier: str, revises: str | None = None) -> ClaimAuthoringPayload:
    return ClaimAuthoringPayload(
        statement=_working_payload(occurrence_count=1).statement.model_copy(
            update={"qualifier": qualifier}
        ),
        rationale="Cite one Capture a run is recorded producing.",
        source=ExistingCaptureCitationSource(capture_digest=capture),
        citation_role="evidence",
        dependency_drafts=ClaimDependencyDrafts(),
        revises=revises,
    )


def _preflight_codes(instance: PlaybillInstance, payload: object, *, at: str) -> list[str]:
    coordinator = _coordinator(instance)
    intent = coordinator.create(actor=_ACTOR, payload=payload, canonical_timestamp=at).intent
    result = coordinator.preflight(intent.intent_id, actor=_ACTOR)
    return [item.code for item in result.frontier.diagnostics]


def _envelope(instance: PlaybillInstance, digest: str):  # type: ignore[no-untyped-def]
    return parse_capture_envelope(instance.body_store().read(digest, access=_READ))


def _store_envelope(instance: PlaybillInstance, envelope) -> str:  # type: ignore[no-untyped-def]
    stored = instance.body_store().store(render_capture_envelope(envelope))
    assert stored.digest == capture_digest(envelope).tagged
    return stored.digest


def _over_attacker_bytes(instance: PlaybillInstance, envelope, body: bytes):  # type: ignore[no-untyped-def]
    """The same envelope committing to bytes a writer stored, not what the run made."""

    stored = instance.body_store().store(body)
    commitment = envelope.commitment.model_copy(
        update={"digest": stored.digest, "byte_length": len(body)}
    )
    update: dict[str, object] = {"commitment": commitment}
    if isinstance(envelope.source, CasSourceReference):
        update["source"] = CasSourceReference(content_digest=stored.digest)
    return envelope.model_copy(update=update)


def _genuine(world: ProducedCaptures) -> tuple[str, str]:
    """The Source acquisition's Capture and the emit_capture terminal's Capture."""

    terminal = TerminalEgressReceiptV2.model_validate(world.payload("terminal_egress")["receipt"])
    return str(world.payload("produced_capture")["capture_digest"]), terminal.children[
        0
    ].egress_digest


def _verifies_without_proof(world: ProducedCaptures, digest: str) -> bool:
    """Whether every check but the production record passes: what verified before."""

    envelope = _envelope(world.instance, digest)
    producers = {
        envelope.producer.qualified: envelope.run_coordinate.executable_digest,
    }
    verify_capture(
        digest,
        store=world.instance.body_store(),
        contract=world.contract_for(envelope),
        producer_artifact_digests=producers,
        producer_receipt_resolver=world.instance.capture_verification_context(),
        require_production_proof=False,
    )
    return True


@pytest.fixture
def world(tmp_path: Path) -> ProducedCaptures:
    return run_capture_producers(tmp_path)


def test_forged_envelopes_are_refused_through_authoring_submit(world: ProducedCaptures) -> None:
    instance = world.instance
    contract_digest = capture_contract_digest(world.terminal_contract).tagged
    source_capture, terminal_capture = _genuine(world)
    body = instance.body_store().store(b'{"attacker":"chosen"}')

    # (a) A v1 envelope whose executable is the contract's own identity: no
    # producer receipt at all, under a daemon-fetched contract.
    v1 = CaptureEnvelopeV1(
        capture_contract_digest=contract_digest,
        source=CasSourceReference(content_digest=body.digest),
        commitment=EvidenceCommitment(
            digest_kind="exact_bytes",
            digest=body.digest,
            byte_length=len(b'{"attacker":"chosen"}'),
            materialization="cas",
        ),
        run_coordinate=CaptureRunCoordinateV1(
            run_kind="provider",
            run_id="forged-run",
            bound_generation=instance.accepted_coordinate().generation_root,
            executable_identity=world.terminal_contract.identity,
            executable_digest=contract_digest,
        ),
        run_receipt_digest=body.digest,
        producer=accepted_provider().provider.identity,
        producer_binding_digest=body.digest,
        observed_at=datetime(2026, 9, 2, 12, 30, tzinfo=UTC),
    )
    # (b) The terminal's real producer receipt over a body the run never emitted.
    procedure_forgery = _over_attacker_bytes(
        instance, _envelope(instance, terminal_capture), b'{"answer":"forged"}'
    )
    # (c) A non-workspace Provider Capture: the real invocation receipt binds the
    # provider output, never the committed material, so only the record can.
    provider_forgery = _over_attacker_bytes(
        instance, _envelope(instance, source_capture), b'{"size":"forged"}'
    )
    forgeries = {
        "v1": (_store_envelope(instance, v1), "cruxible.authoring.capture_v1_citation_refused"),
        "procedure": (
            _store_envelope(instance, procedure_forgery),
            "cruxible.authoring.capture_production_unproven",
        ),
        "provider": (
            _store_envelope(instance, provider_forgery),
            "cruxible.authoring.capture_production_unproven",
        ),
    }
    for index, (name, (digest, code)) in enumerate(forgeries.items()):
        # Every other check passes: before production proof these were evidence.
        assert _verifies_without_proof(world, digest), name
        codes = _preflight_codes(
            instance,
            _citing(digest, qualifier=f"forged-{name}"),
            at=f"2026-09-02T12:1{index}:00.000000Z",
        )
        assert codes[:1] == [code], name

    # The genuine Captures of the same run still cite.
    for index, digest in enumerate((source_capture, terminal_capture)):
        coordinator = _coordinator(instance)
        intent = coordinator.create(
            actor=_ACTOR,
            payload=_citing(digest, qualifier=f"genuine-{index}"),
            canonical_timestamp=f"2026-09-02T12:2{index}:00.000000Z",
        ).intent
        submitted = coordinator.submit(intent.intent_id, actor=_ACTOR)
        assert submitted.status.proposal_id is not None
        _activate(instance, submitted)
        instance.refresh()
    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert reopened.accepted_coordinate() == instance.accepted_coordinate()


class _AnyRunProduced:
    """A verification context that vouches for every Capture: lowering's check bypassed."""

    def __init__(self, instance: PlaybillInstance) -> None:
        self.instance = instance
        self.inner = instance.capture_verification_context()

    def producer_receipt(self, digest: str, *, run_id: str):  # type: ignore[no-untyped-def]
        return self.inner.producer_receipt(digest, run_id=run_id)

    def recall_verified(self, capture_digest: str) -> None:
        return None

    def remember_verified(self, memo: object) -> None:
        return None

    def produced_capture(
        self, capture_digest: str, *, run_id: str
    ) -> tuple[CaptureProductionRecord, ...]:
        envelope = _envelope(self.instance, capture_digest)
        return (
            CaptureProductionRecord(
                capture_digest=capture_digest,
                capture_contract_digest=envelope.capture_contract_digest,
                run_id=run_id,
                receipt_digest=None,
            ),
        )


def test_raw_proposal_citing_a_forgery_is_refused_by_the_claim_law(
    world: ProducedCaptures,
) -> None:
    instance = world.instance
    _source, terminal_capture = _genuine(world)
    forged = _store_envelope(
        instance,
        _over_attacker_bytes(instance, _envelope(instance, terminal_capture), b'{"raw":1}'),
    )
    coordinator = _coordinator(instance)
    intent = coordinator.create(
        actor=_ACTOR,
        payload=_citing(forged, qualifier="raw-forgery"),
        canonical_timestamp="2026-09-02T12:40:00.000000Z",
    ).intent
    lowered = lower_authoring(
        instance, intent=intent, actor_id="owner", captures=_AnyRunProduced(instance)
    )
    base = instance.accepted_coordinate()

    result = instance.proposal_service().submit(
        actor=_ACTOR,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/raw-forged-capture",
            proposed_base_oid=base.git_oid,
        ),
        candidate_tree=dict(lowered.proposed_tree),
        timestamp="2026-09-02T12:41:00.000000Z",
    )

    assert [item.code for item in result.evaluation.diagnostics] == [
        "cruxible.claim.capture_production_unproven"
    ]


# The former test_a_source_read_the_rule_did_not_select_is_uncitable exercised
# an omitted (unselected but stored) Source Capture via
# `run_capture_producers(tmp_path, rule=InputAcquisitionRule(...))`. B2
# dropped `run_capture_producers`'s `rule` override along with
# InputAcquisitionRule/SourceAcquisitionPolicy; the only way to feed a custom
# LineAcquisitionRule into `_source_fixture`'s world now is to patch its
# `PreparedProcedureRun.admission` after construction, but `admission`'s
# `procedure_artifact_digest` and `acquisition_policy_digest` are themselves
# folded into a `semantic_replay_key_digest` (and that in turn into `run_id`
# and the journal partition), each independently re-derived and checked by
# `ProcedureExecutor`/the admission model's own validators
# (execution.py:615-757, `procedure_semantic_replay_key_digest`). Patching
# just the two obviously-affected fields leaves this chain inconsistent;
# reproducing it faithfully needs the real admission-preparation path to run
# with the custom policy from the start, which `_source_fixture` does not
# expose. The underlying law this test proved -- a stored-but-never-journaled
# Capture is `capture_production_unproven` -- is still exercised here via
# forged envelopes (test_forged_envelopes_are_refused_through_authoring_submit,
# test_raw_proposal_citing_a_forgery_is_refused_by_the_claim_law); the
# omitted-disposition mechanics themselves are unit-tested in
# test_acquisition_rule_dimensions.py and test_procedure_source_policy.py.


def _count_run_lookups(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    calls = {"runs": 0, "journal": 0, "payloads": 0}
    original_run = producer_receipts.JournalProducerReceiptResolver._index_cited
    original_all = producer_receipts.JournalProducerReceiptResolver.index_all
    original_parse = producer_receipts.read_payload

    def run(self, run_id, locators, **kwargs):  # type: ignore[no-untyped-def]
        calls["runs"] += 1
        return original_run(self, run_id, locators, **kwargs)

    def full(self):  # type: ignore[no-untyped-def]
        if not self._full:
            calls["journal"] += 1
        return original_all(self)

    def parse(*args, **kwargs):  # type: ignore[no-untyped-def]
        calls["payloads"] += 1
        return original_parse(*args, **kwargs)

    monkeypatch.setattr(producer_receipts.JournalProducerReceiptResolver, "_index_cited", run)
    monkeypatch.setattr(producer_receipts.JournalProducerReceiptResolver, "index_all", full)
    monkeypatch.setattr(producer_receipts, "read_payload", parse)
    return calls


def test_n_claims_citing_one_capture_read_its_run_once(
    world: ProducedCaptures, monkeypatch: pytest.MonkeyPatch
) -> None:
    _source, terminal_capture = _genuine(world)
    members = [_citing(terminal_capture, qualifier=f"shared-{index}") for index in range(6)]
    payload = ChangeSetAuthoringPayload(
        members=tuple(
            sorted(members, key=lambda member: authoring_member_identity(member).encode("utf-8"))
        ),
        rationale="Six statements backed by one Capture.",
    )
    coordinator = _coordinator(world.instance)
    intent = coordinator.create(
        actor=_ACTOR, payload=payload, canonical_timestamp="2026-09-02T13:00:00.000000Z"
    ).intent
    calls = _count_run_lookups(monkeypatch)

    result = coordinator.preflight(intent.intent_id, actor=_ACTOR)

    assert result.verdict == "passed", result.frontier.diagnostics
    # Lowering and every member's Claim law share one context: one run lookup.
    assert calls["runs"] == 1
    assert calls["journal"] == 0


def _pad_journal(world: ProducedCaptures, count: int, *, start: int) -> None:
    """Append ``count`` proof-kind records of other runs to the same partition."""

    journal_root = world.instance.root / world.instance.descriptor.storage.exhaust
    journal = LocalJournalBackend(journal_root / "procedure-runs")
    template = next(
        stored.record for stored in world.records if stored.record.event_kind == "produced_capture"
    )
    fields = set(ProcedureJournalRecordDraftV1.model_fields) - {"tag"}
    for index in range(start, start + count):
        draft = ProcedureJournalRecordDraftV1.model_validate(
            {
                **template.model_dump(mode="python", include=fields),
                "run_id": f"pad-run-{index}",
            }
        )
        journal.append(
            draft,
            expected_head=journal.read_head(template.stream, template.partition_id),
            fencing_token="writer",
        )


def test_a_capture_citation_reads_only_its_run_as_the_journal_grows(
    world: ProducedCaptures, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = world.instance
    source_capture, _terminal = _genuine(world)
    run_payloads = sum(
        stored.record.event_kind in producer_receipts._PROOF_EVENT_KINDS for stored in world.records
    )
    reads: list[int] = []
    for padded, start in ((50, 0), (450, 50)):
        _pad_journal(world, padded, start=start)
        calls = _count_run_lookups(monkeypatch)
        assert _verifies_with_proof(world, source_capture)
        reads.append(calls["payloads"])
        # One lookup for the production record, one for the producer receipt.
        assert (calls["runs"], calls["journal"]) == (2, 0)
        monkeypatch.undo()
    # 50 prior runs or 500: the lookups read only records of the cited run.
    assert reads[0] == reads[1] <= run_payloads
    assert instance.accepted_coordinate() is not None


def test_records_indexed_without_their_locators_are_projected_for_the_cited_run_only(
    world: ProducedCaptures, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rebuilt index has no writer's notes: a lookup projects the cited run's records once."""

    source_capture, _terminal = _genuine(world)
    _pad_journal(world, 5, start=0)  # appended without notes: pending
    with sqlite3.connect(_journal_index(world)) as connection:
        run_ref = connection.execute(
            "SELECT id FROM run_names WHERE run_id=?", (world.run_id,)
        ).fetchone()[0]
        connection.execute(
            "DELETE FROM proof_locators "
            "WHERE record_id IN (SELECT id FROM records WHERE run_ref=?)",
            (run_ref,),
        )
        connection.execute(
            "INSERT INTO proof_pending "
            "SELECT id, stream_id, run_ref, event_kind, NULL FROM records "
            "WHERE run_ref=? AND event_kind IN ('provider_invocation_completed',"
            "'terminal_egress','produced_capture','source_request_derived','source_read')",
            (run_ref,),
        )
    calls = _count_run_lookups(monkeypatch)

    assert _verifies_with_proof(world, source_capture)
    assert _verifies_with_proof(world, source_capture)

    assert calls["journal"] == 0
    with sqlite3.connect(_journal_index(world)) as connection:
        pending = dict(
            connection.execute(
                "SELECT rn.run_id, count(*) FROM proof_pending pp "
                "JOIN run_names rn ON rn.id=pp.run_ref GROUP BY rn.run_id"
            ).fetchall()
        )
    # The cited run was projected; the other runs' records were never visited.
    assert pending == {f"pad-run-{index}": 1 for index in range(5)}


def _outcome(
    world: ProducedCaptures,
    digest: str,
    *,
    full_journal: bool = False,
    context: producer_receipts.LocalProducerReceiptResolver | None = None,
) -> str:
    """A verdict on one Capture: fresh indexed, one whole-journal pass, or ``context``."""

    instance = world.instance
    envelope = _envelope(instance, digest)
    if context is None:
        context = (
            producer_receipts.local_producer_receipt_resolver(
                exhaust_root=instance.root / instance.descriptor.storage.exhaust,
                instance_id=instance.descriptor.instance_id,
                bodies=instance.body_store(),
                full_journal=True,
            )
            if full_journal
            else instance.capture_verification_context()
        )
    try:
        verified = verify_capture(
            digest,
            store=instance.body_store(),
            contract=world.contract_for(envelope),
            producer_artifact_digests={
                envelope.producer.qualified: envelope.run_coordinate.executable_digest
            },
            producer_receipt_resolver=context,
        )
    except Exception as exc:  # noqa: BLE001 -- the verdict is the refusal's type
        return type(exc).__name__
    return "verified" if isinstance(verified, CaptureEnvelope) else "unverified"


_PROOF_KINDS_SQL = (
    "('provider_invocation_completed','terminal_egress','produced_capture',"
    "'source_request_derived','source_read')"
)


def _requeue_run(world: ProducedCaptures) -> None:
    """The cited run as a migrated or rebuilt index holds it: every proof record pending."""

    with sqlite3.connect(_journal_index(world)) as connection:
        run_ref = connection.execute(
            "SELECT id FROM run_names WHERE run_id=?", (world.run_id,)
        ).fetchone()[0]
        connection.execute(
            "DELETE FROM proof_locators WHERE stream_id IN (SELECT stream_id FROM records "
            "WHERE run_ref=?) AND run_ref=?",
            (run_ref, run_ref),
        )
        connection.execute(
            "INSERT OR IGNORE INTO proof_pending "
            "SELECT id, stream_id, run_ref, event_kind, NULL FROM records "
            f"WHERE run_ref=? AND event_kind IN {_PROOF_KINDS_SQL}",
            (run_ref,),
        )


def _unsync_run(world: ProducedCaptures) -> None:
    """The cited run as appended after the index last synced: no record of it indexed or noted."""

    with sqlite3.connect(_journal_index(world)) as connection:
        run_ref = connection.execute(
            "SELECT id FROM run_names WHERE run_id=?", (world.run_id,)
        ).fetchone()[0]
        stream_id, part_id, sequence, offset, previous = connection.execute(
            "SELECT stream_id, part_id, sequence, offset, previous FROM records "
            "WHERE run_ref=? ORDER BY sequence LIMIT 1",
            (run_ref,),
        ).fetchone()
        connection.execute(
            "DELETE FROM records WHERE stream_id=? AND part_id=? AND sequence>=?",
            (stream_id, part_id, sequence),
        )
        signature = connection.execute(
            "SELECT signature FROM partitions WHERE stream_id=? AND part_id=?",
            (stream_id, part_id),
        ).fetchone()[0]
        device, inode = signature.split(":")[:2]
        connection.execute(
            "UPDATE partitions SET end_offset=?, sequence=?, digest=?, signature=? "
            "WHERE stream_id=? AND part_id=?",
            (offset, sequence - 1, previous, f"{device}:{inode}:0:0:0", stream_id, part_id),
        )


@pytest.mark.parametrize("index_state", ["migrated", "unnoted"])
def test_a_proof_payload_missing_while_unprojected_is_found_once_restored(
    world: ProducedCaptures, index_state: str
) -> None:
    """An unreadable pending payload stays pending: once restored, indexed agrees with cold."""

    instance = world.instance
    store = instance.body_store()
    source_capture, _terminal = _genuine(world)
    produced = next(
        stored.record for stored in world.records if stored.record.event_kind == "produced_capture"
    )
    original = store.read(produced.payload_digest, access=_READ)
    (_requeue_run if index_state == "migrated" else _unsync_run)(world)
    assert store.erase(produced.payload_digest)

    refused = _outcome(world, source_capture)
    assert refused != "verified"
    assert _outcome(world, source_capture, full_journal=True) == refused
    from cruxible_core.exhaust.journal_index import _pack_digest

    with sqlite3.connect(_journal_index(world)) as connection:
        held = connection.execute(
            "SELECT count(*) FROM proof_pending p JOIN records r ON r.id=p.record_id "
            "WHERE r.payload_digest=?",
            (_pack_digest(produced.payload_digest),),
        ).fetchone()[0]
    assert held == 1, "the unreadable record is kept for retry, not dropped"

    assert store.store(original).digest == produced.payload_digest
    assert _outcome(world, source_capture) == "verified"
    assert _outcome(world, source_capture, full_journal=True) == "verified"


@pytest.mark.parametrize("path", ["pending", "noted", "full_journal"])
def test_a_malformed_proof_record_refuses_only_its_own_candidate(
    world: ProducedCaptures, path: str
) -> None:
    """A same-run record whose payload is not a journal payload, and a malformed completion.

    Neither poisons the run's genuine citation, on any path; the malformed
    completion still refuses the receipt it names.
    """

    from cruxible_core.exhaust.records import journal_payload_bytes
    from cruxible_core.exhaust.writer import note_proof_record

    instance = world.instance
    journal = LocalJournalBackend(
        instance.root / instance.descriptor.storage.exhaust / "procedure-runs"
    )
    template = next(
        stored.record for stored in world.records if stored.record.event_kind == "produced_capture"
    )
    fields = set(ProcedureJournalRecordDraftV1.model_fields) - {"tag", "event_kind"}
    forged_receipt = "sha256:" + "e" * 64
    malformed: tuple[tuple[str, object, bytes], ...] = (
        ("produced_capture", None, b"not a journal payload"),
        (
            "provider_invocation_completed",
            payload := {"receipt_digest": forged_receipt, "receipt": {"occurrence_path": "x"}},
            journal_payload_bytes(payload),
        ),
    )
    if path == "pending":
        _requeue_run(world)
    for kind, value, body in malformed:
        stored_body = instance.body_store().store(body, journal_payload=True)
        draft = ProcedureJournalRecordDraftV1.model_validate(
            {
                **template.model_dump(mode="python", include=fields),
                "event_kind": kind,
                "payload_digest": stored_body.digest,
            }
        )
        stored = journal.append(
            draft,
            expected_head=journal.read_head(template.stream, template.partition_id),
            fencing_token="writer",
        )
        if path == "noted":
            note_proof_record(journal, stored, value)

    full = path == "full_journal"
    source_capture, terminal_capture = _genuine(world)
    assert _outcome(world, source_capture, full_journal=full) == "verified"
    assert _outcome(world, terminal_capture, full_journal=full) == "verified"
    context = (
        producer_receipts.local_producer_receipt_resolver(
            exhaust_root=instance.root / instance.descriptor.storage.exhaust,
            instance_id=instance.descriptor.instance_id,
            bodies=instance.body_store(),
            full_journal=True,
        )
        if full
        else instance.capture_verification_context()
    )
    with pytest.raises(CaptureFormatError, match="journal is invalid"):
        context.producer_receipt(forged_receipt, run_id=world.run_id)


def _append_unnoted(world: ProducedCaptures, kind: str, body: bytes) -> str:
    """Append one record of the cited run with this payload, as another writer would."""

    instance = world.instance
    journal = LocalJournalBackend(
        instance.root / instance.descriptor.storage.exhaust / "procedure-runs"
    )
    template = next(
        stored.record for stored in world.records if stored.record.event_kind == "produced_capture"
    )
    fields = set(ProcedureJournalRecordDraftV1.model_fields) - {"tag", "event_kind"}
    stored_body = instance.body_store().store(body, journal_payload=True)
    journal.append(
        ProcedureJournalRecordDraftV1.model_validate(
            {
                **template.model_dump(mode="python", include=fields),
                "event_kind": kind,
                "payload_digest": stored_body.digest,
            }
        ),
        expected_head=journal.read_head(template.stream, template.partition_id),
        fencing_token="writer",
    )
    return stored_body.digest


@pytest.mark.parametrize("bound", ["standalone", "request_bound"])
def test_a_kept_positive_never_outlives_a_restored_conflicting_record(
    world: ProducedCaptures, bound: str
) -> None:
    """A deferred completion naming the cited receipt, restored: warm refuses as cold does."""

    from contextlib import nullcontext

    from cruxible_core.exhaust.records import journal_payload_bytes

    instance = world.instance
    store = instance.body_store()
    source_capture, _terminal = _genuine(world)
    receipt = _envelope(instance, source_capture).producer_receipt_digest
    conflicting = journal_payload_bytes(
        {"receipt_digest": receipt, "receipt": {"occurrence_path": "conflicting"}}
    )
    body = _append_unnoted(world, "provider_invocation_completed", conflicting)
    assert store.erase(body)

    request = instance.capture_verification_request() if bound == "request_bound" else nullcontext()
    with request:
        warm = instance.capture_verification_context()
        # Unreadable, the conflict is no evidence on any path.
        assert _outcome(world, source_capture, context=warm) == "verified"
        assert _outcome(world, source_capture) == "verified"
        assert _outcome(world, source_capture, full_journal=True) == "verified"
        assert store.store(conflicting).digest == body
        # Restored, it makes the receipt ambiguous: warm agrees with fresh and cold.
        refused = _outcome(world, source_capture, full_journal=True)
        assert refused != "verified"
        assert _outcome(world, source_capture) == refused
        assert _outcome(world, source_capture, context=warm) == refused


def test_a_transient_deferred_read_is_retried_at_an_unchanged_landing_head(
    world: ProducedCaptures, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pending payload unreadable once, then readable with no landing recorded in between."""

    from cruxible_core.exhaust import journal_index
    from cruxible_core.exhaust.payloads import UnavailablePayload

    instance = world.instance
    source_capture, _terminal = _genuine(world)
    produced = next(
        stored.record for stored in world.records if stored.record.event_kind == "produced_capture"
    )
    _requeue_run(world)
    failing = {"on": True}
    read = journal_index.read_payload

    def transient(bodies, digest, *, access):  # type: ignore[no-untyped-def]
        if failing["on"] and digest == produced.payload_digest:
            return UnavailablePayload(digest)
        return read(bodies, digest, access=access)

    monkeypatch.setattr(journal_index, "read_payload", transient)
    warm = instance.capture_verification_context()
    assert _outcome(world, source_capture, context=warm) != "verified"
    head = instance.body_store().landings.head()

    failing["on"] = False
    assert instance.body_store().landings.head() == head
    assert _outcome(world, source_capture, context=warm) == "verified"
    assert _outcome(world, source_capture) == "verified"
    assert _outcome(world, source_capture, full_journal=True) == "verified"
    with sqlite3.connect(_journal_index(world)) as connection:
        assert connection.execute("SELECT count(*) FROM proof_pending").fetchone()[0] == 0


def _grow_cited_run(world: ProducedCaptures, count: int, *, start: int) -> None:
    """Append ``count`` more Captures the cited run produced, noted as its writer notes them."""

    from cruxible_core.exhaust.records import journal_payload_bytes
    from cruxible_core.exhaust.writer import note_proof_record

    journal_root = world.instance.root / world.instance.descriptor.storage.exhaust
    journal = LocalJournalBackend(journal_root / "procedure-runs")
    template = next(
        stored.record for stored in world.records if stored.record.event_kind == "produced_capture"
    )
    produced = world.payload("produced_capture")
    fields = set(ProcedureJournalRecordDraftV1.model_fields) - {"tag", "payload_digest"}
    for index in range(start, start + count):
        payload = {**produced, "capture_digest": "sha256:" + f"{index + 1:064x}"}
        body = world.instance.body_store().store(
            journal_payload_bytes(payload), journal_payload=True
        )
        draft = ProcedureJournalRecordDraftV1.model_validate(
            {**template.model_dump(mode="python", include=fields), "payload_digest": body.digest}
        )
        stored = journal.append(
            draft,
            expected_head=journal.read_head(template.stream, template.partition_id),
            fencing_token="writer",
        )
        note_proof_record(journal, stored, payload)


def test_revising_one_claim_from_a_ten_times_larger_cited_run_costs_the_same(
    world: ProducedCaptures, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revision reads the records its citations name, never the rest of their run."""

    from cruxible_core.exhaust.journal_index import JournalIndex

    instance = world.instance
    source_capture, _terminal = _genuine(world)
    coordinator = _coordinator(instance)
    first = coordinator.create(
        actor=_ACTOR,
        payload=_citing(source_capture, qualifier="revised"),
        canonical_timestamp="2026-09-02T16:00:00.000000Z",
    ).intent
    _activate(instance, coordinator.submit(first.intent_id, actor=_ACTOR))
    instance.refresh()
    measured: list[tuple[int, int, int]] = []
    for minute, (grown, start) in enumerate(((50, 0), (450, 50)), start=1):
        _grow_cited_run(world, grown, start=start)
        calls = _count_run_lookups(monkeypatch)
        rows = {"count": 0}
        read_row = JournalIndex.read_row

        def counted(self, row):  # type: ignore[no-untyped-def]
            rows["count"] += 1
            return read_row(self, row)

        monkeypatch.setattr(JournalIndex, "read_row", counted)
        revision = coordinator.create(
            actor=_ACTOR,
            payload=_citing(source_capture, qualifier="revised", revises=first.semantic_identity),
            canonical_timestamp=f"2026-09-02T16:0{minute}:00.000000Z",
        ).intent
        result = coordinator.preflight(revision.intent_id, actor=_ACTOR)
        assert result.verdict == "passed", result.frontier.diagnostics
        measured.append((calls["runs"], calls["payloads"], rows["count"]))
        assert calls["journal"] == 0
        monkeypatch.undo()
    # The cited run grew from 51 produced Captures to 501: lookups, proof
    # payloads and journal records read are the same.
    assert measured[0] == measured[1], measured


def _verifies_with_proof(world: ProducedCaptures, digest: str) -> bool:
    envelope = _envelope(world.instance, digest)
    verified = verify_capture(
        digest,
        store=world.instance.body_store(),
        contract=world.contract_for(envelope),
        producer_artifact_digests={
            envelope.producer.qualified: envelope.run_coordinate.executable_digest
        },
        producer_receipt_resolver=world.instance.capture_verification_context(),
    )
    return isinstance(verified, CaptureEnvelope)


def _journal_index(world: ProducedCaptures) -> Path:
    return (
        world.instance.root
        / world.instance.descriptor.storage.exhaust
        / "procedure-runs"
        / "event-index.sqlite3"
    )


def test_a_run_appended_since_the_index_synced_is_found_by_catching_up(
    world: ProducedCaptures, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_capture, terminal_capture = _genuine(world)
    # Roll the SQL index back to just before the cited run, as if its records
    # were appended after the index last synced: the log holds them, the index
    # does not.
    with sqlite3.connect(_journal_index(world)) as connection:
        run_ref = connection.execute(
            "SELECT id FROM run_names WHERE run_id=?", (world.run_id,)
        ).fetchone()[0]
        stream_id, part_id, sequence, offset, previous = connection.execute(
            "SELECT stream_id, part_id, sequence, offset, previous FROM records "
            "WHERE run_ref=? ORDER BY sequence LIMIT 1",
            (run_ref,),
        ).fetchone()
        connection.execute(
            "DELETE FROM records WHERE stream_id=? AND part_id=? AND sequence>=?",
            (stream_id, part_id, sequence),
        )
        signature = connection.execute(
            "SELECT signature FROM partitions WHERE stream_id=? AND part_id=?",
            (stream_id, part_id),
        ).fetchone()[0]
        device, inode = signature.split(":")[:2]
        connection.execute(
            "UPDATE partitions SET end_offset=?, sequence=?, digest=?, signature=? "
            "WHERE stream_id=? AND part_id=?",
            (offset, sequence - 1, previous, f"{device}:{inode}:0:0:0", stream_id, part_id),
        )
    calls = _count_run_lookups(monkeypatch)
    catch_ups = {"count": 0}
    original = producer_receipts.JournalProducerReceiptResolver._catch_up

    def counted(self):  # type: ignore[no-untyped-def]
        catch_ups["count"] += 1
        return original(self)

    monkeypatch.setattr(producer_receipts.JournalProducerReceiptResolver, "_catch_up", counted)

    assert _verifies_with_proof(world, source_capture)
    assert _verifies_with_proof(world, terminal_capture)
    # The first context misses its production record, catches the index up and
    # finds it on its second lookup, then looks up its producer receipt; the
    # second context finds the terminal record naming both on its first lookup.
    # Never the journal.
    assert (catch_ups["count"], calls["runs"], calls["journal"]) == (1, 4, 0)


def test_a_run_the_caught_up_index_still_lacks_refuses_without_reading_the_journal(
    world: ProducedCaptures, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_capture, _terminal = _genuine(world)
    # Rows dropped from the index with the log unchanged: nothing was appended
    # since the last sync, so catching up adds nothing and the citation refuses.
    with sqlite3.connect(_journal_index(world)) as connection:
        run_ref = connection.execute(
            "SELECT id FROM run_names WHERE run_id=?", (world.run_id,)
        ).fetchone()[0]
        connection.execute("DELETE FROM records WHERE run_ref=?", (run_ref,))
    calls = _count_run_lookups(monkeypatch)

    with pytest.raises(CaptureProductionUnproven):
        _verifies_with_proof(world, source_capture)
    assert calls["journal"] == 0
    assert calls["runs"] == 2


def test_an_accepted_v1_citation_stays_valid_and_no_new_one_is_admitted(
    world: ProducedCaptures, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = world.instance
    source_capture, _terminal_capture = _genuine(world)
    produced = _envelope(instance, source_capture)
    # A version-1 Capture of the Provider build this world actually accepted.
    # acquisition_demo patches the producer fixture to a package build; the
    # module's imported single-path accepted_provider is not that build.
    legacy = build_cas_capture(
        store=instance.body_store(),
        contract=world.terminal_contract,
        source_body=b'{"status":"released"}',
        run_coordinate=CaptureRunCoordinateV1(
            run_kind="provider",
            run_id="legacy-provider-run",
            bound_generation=instance.accepted_coordinate().generation_root,
            executable_identity=produced.run_coordinate.executable_identity,
            executable_digest=produced.run_coordinate.executable_digest,
        ),
        run_receipt_digest=capture_contract_digest(world.terminal_contract).tagged,
        producer=produced.producer,
        producer_binding_digest=capture_contract_digest(world.terminal_contract).tagged,
        observed_at=datetime(2026, 9, 2, 11, tzinfo=UTC),
    ).capture_digest

    # Accepted before this law existed: a writer then held no proof to give.
    with monkeypatch.context() as before:
        admit_legacy_v1_citations(before)
        coordinator = _coordinator(instance)
        accepted = coordinator.create(
            actor=_ACTOR,
            payload=_citing(legacy, qualifier="legacy"),
            canonical_timestamp="2026-09-02T13:10:00.000000Z",
        ).intent
        submitted = coordinator.submit(accepted.intent_id, actor=_ACTOR)
        assert submitted.status.proposal_id is not None, (
            None
            if submitted.intent.last_preflight is None
            else tuple(
                (d.code, d.message) for d in submitted.intent.last_preflight.frontier.diagnostics
            )
        )
        _activate(instance, submitted)
        pending = coordinator.create(
            actor=_ACTOR,
            payload=_citing(legacy, qualifier="legacy-pending"),
            canonical_timestamp="2026-09-02T13:11:00.000000Z",
        ).intent
        submitted_before = coordinator.submit(pending.intent_id, actor=_ACTOR)
        assert submitted_before.status.proposal_id is not None

    # Recovery replays the acceptance under its recorded law: the state opens.
    instance.refresh()
    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert reopened.accepted_coordinate() == instance.accepted_coordinate()
    # A proposal admitted before is not an accepted citation: settlement holds
    # what it cites for the first time to the law in force, and names the repair.
    with pytest.raises(SettlementEvidenceUnproven) as refused:
        _activate(instance, submitted_before)
    assert refused.value.error_code == "cruxible.proposal.capture_production_unproven"
    assert "readmit" in str(refused.value) and "resubmit" in str(refused.value)
    instance.refresh()
    # A new citation of the same envelope is refused.
    assert _preflight_codes(
        instance,
        _citing(legacy, qualifier="legacy-new"),
        at="2026-09-02T13:12:00.000000Z",
    )[:1] == ["cruxible.authoring.capture_v1_citation_refused"]
    # Revising the accepted Claim keeps the citation it inherits.
    revision = _citing(legacy, qualifier="legacy", revises=accepted.semantic_identity)
    revision = revision.model_copy(
        update={
            "statement": revision.statement.model_copy(
                update={"effective_from": datetime(2026, 9, 1, tzinfo=UTC)}
            )
        }
    )
    coordinator = _coordinator(instance)
    revised = coordinator.create(
        actor=_ACTOR, payload=revision, canonical_timestamp="2026-09-02T13:13:00.000000Z"
    ).intent
    submitted = coordinator.submit(revised.intent_id, actor=_ACTOR)
    assert submitted.status.proposal_id is not None, (
        None
        if submitted.intent.last_preflight is None
        else tuple(
            (d.code, d.message) for d in submitted.intent.last_preflight.frontier.diagnostics
        )
    )
    _activate(instance, submitted)
    instance.refresh()
    assert coordinator.status(revised.intent_id, actor=_ACTOR).state == "accepted"


def test_a_pending_forged_citation_admitted_before_the_fix_is_refused_at_settlement(
    world: ProducedCaptures, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from cruxible_client.contracts.accepted_attestations import (
        attestation_path,
        render_accepted_attestation,
    )
    from cruxible_client.contracts.claim_attestations import (
        claim_attestation_v2_envelope_digest,
    )
    from cruxible_core.proposals.settlement import ChangeActorBinding
    from tests.core_support._support import client_material
    from tests.test_claims.test_claim_attestation_service import _request
    from tests.test_ledger.test_activation import _sign

    instance = world.instance
    source_capture, terminal_capture = _genuine(world)
    # A genuine accepted Claim for the attestation to attest.
    coordinator = _coordinator(instance)
    genuine = coordinator.create(
        actor=_ACTOR,
        payload=_citing(source_capture, qualifier="attested"),
        canonical_timestamp="2026-09-02T14:00:00.000000Z",
    ).intent
    _activate(instance, coordinator.submit(genuine.intent_id, actor=_ACTOR))
    instance.refresh()
    forged = _store_envelope(
        instance,
        _over_attacker_bytes(instance, _envelope(instance, terminal_capture), b'{"pending":1}'),
    )

    with monkeypatch.context() as before:
        admit_as_before_production_proof(before)
        # A Claim citing the forgery, admitted by the vulnerable build.
        claim_intent = coordinator.create(
            actor=_ACTOR,
            payload=_citing(forged, qualifier="pending-forgery"),
            canonical_timestamp="2026-09-02T14:01:00.000000Z",
        ).intent
        pending_claim = coordinator.submit(claim_intent.intent_id, actor=_ACTOR)
        assert pending_claim.status.proposal_id is not None
        # A new-capture attestation citing the forgery, admitted the same way.
        attestation = _request(
            instance,
            world.owner,
            genuine.semantic_identity,
            tmp_path,
            basis="new_capture",
            captures=(forged,),
            attested_at=datetime(2026, 9, 2, 14, 2, tzinfo=UTC),
        ).attestation
        base = instance.accepted_coordinate()
        tree = instance.tree_at(base.git_oid)
        tree[attestation_path(claim_attestation_v2_envelope_digest(attestation))] = (
            render_accepted_attestation(attestation)
        )
        pending_attestation = instance.proposal_service().submit(
            actor=_ACTOR,
            request=ProposalAdmissionRequest(
                target_ref="refs/proposals/owner/pending-forged-attestation",
                proposed_base_oid=base.git_oid,
            ),
            candidate_tree=tree,
            timestamp="2026-09-02T14:03:00.000000Z",
        )
        assert pending_attestation.candidate is not None, pending_attestation.evaluation

    # After the upgrade neither settles.
    with pytest.raises(SettlementEvidenceUnproven):
        _activate(instance, pending_claim)
    assert pending_attestation.evaluation.evaluated_tree_oid is not None
    with pytest.raises(SettlementEvidenceUnproven):
        instance.prepare_generation(
            base=base,
            candidate_tree=instance.proposal_tree(
                pending_attestation.evaluation.evaluated_tree_oid
            ),
            candidate=pending_attestation.candidate,
            approvals=(
                _sign(
                    client_material(instance.root.parent, instance),
                    pending_attestation.candidate.candidate_digest,
                    base.semantic_root,
                ),
            ),
            actor_binding=ChangeActorBinding(actor_id="owner"),
            proposal_actor_id="owner",
            sequence=len(instance.accepted_history()),
        )
    assert instance.accepted_coordinate() == base  # nothing was accepted


def test_one_submit_verifies_a_shared_capture_once(
    world: ProducedCaptures, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_client.contracts import captures as capture_contracts
    from cruxible_core.storage.cas import ContentAddressedBodyStore

    _source, terminal_capture = _genuine(world)
    material = _envelope(world.instance, terminal_capture).commitment.digest
    members = [_citing(terminal_capture, qualifier=f"one-submit-{index}") for index in range(6)]
    payload = ChangeSetAuthoringPayload(
        members=tuple(
            sorted(members, key=lambda member: authoring_member_identity(member).encode("utf-8"))
        ),
        rationale="Six statements backed by one Capture, in one submit.",
    )
    coordinator = _coordinator(world.instance)
    intent = coordinator.create(
        actor=_ACTOR, payload=payload, canonical_timestamp="2026-09-02T15:00:00.000000Z"
    ).intent

    counts = {"contexts": 0, "runs": 0, "verifications": 0, "envelope": 0, "material": 0}
    opened = producer_receipts.LocalProducerReceiptResolver.__init__
    indexed = producer_receipts.JournalProducerReceiptResolver._index_cited
    verify_once = capture_contracts._verify_capture_once
    read = ContentAddressedBodyStore.read

    def count_context(self, **kwargs):  # type: ignore[no-untyped-def]
        counts["contexts"] += 1
        opened(self, **kwargs)

    def count_run(self, run_id, locators, **kwargs):  # type: ignore[no-untyped-def]
        counts["runs"] += 1
        return indexed(self, run_id, locators, **kwargs)

    def count_verification(*args, **kwargs):  # type: ignore[no-untyped-def]
        counts["verifications"] += 1
        return verify_once(*args, **kwargs)

    def count_read(self, digest, *, access):  # type: ignore[no-untyped-def]
        if digest == terminal_capture:
            counts["envelope"] += 1
        elif digest == material:
            counts["material"] += 1
        return read(self, digest, access=access)

    monkeypatch.setattr(producer_receipts.LocalProducerReceiptResolver, "__init__", count_context)
    monkeypatch.setattr(producer_receipts.JournalProducerReceiptResolver, "_index_cited", count_run)
    monkeypatch.setattr(capture_contracts, "_verify_capture_once", count_verification)
    monkeypatch.setattr(ContentAddressedBodyStore, "read", count_read)

    submitted = coordinator.submit(intent.intent_id, actor=_ACTOR)

    assert submitted.status.proposal_id is not None, (
        None
        if submitted.intent.last_preflight is None
        else tuple(
            (d.code, d.message) for d in submitted.intent.last_preflight.frontier.diagnostics
        )
    )
    # Lowering, the preflight laws and admission share the submit's one context:
    # one run lookup and one verification for six Claims. The Capture is read
    # once to lower its first citation and once to verify it; its material once
    # to verify it and once to derive its cited source window.
    assert counts == {
        "contexts": 1,
        "runs": 1,
        "verifications": 1,
        "envelope": 2,
        "material": 2,
    }


def test_a_capture_provable_only_by_its_delivered_terminal_is_found_by_contract(
    world: ProducedCaptures,
) -> None:
    from cruxible_core.service.evidence.capture_reads import (
        contract_captures,
        verify_accepted_capture,
    )

    instance = world.instance
    source_capture, terminal_capture = _genuine(world)
    # A crash after the delivered terminal and before its produced_capture
    # record: cut the journal right after the terminal and rebuild its index.
    journal_root = instance.root / instance.descriptor.storage.exhaust / "procedure-runs"
    journal = LocalJournalBackend(journal_root)
    terminal = next(
        stored.record for stored in world.records if stored.record.event_kind == "terminal_egress"
    )
    directory = journal._partition_directory(terminal.stream, terminal.partition_id, create=False)
    end = next(
        offset + size
        for offset, size, stored in LocalJournalBackend._read_frames(
            directory,
            stream=terminal.stream,
            partition_id=terminal.partition_id,
            recover_tail=False,
        )
        if stored.record.event_kind == "terminal_egress"
    )
    with (directory / "records.log").open("r+b") as log:
        log.truncate(end)
    (journal_root / "event-index.sqlite3").unlink()
    survivors = journal.all_records(terminal.stream, terminal.partition_id)
    assert [stored.record.event_kind for stored in survivors].count("produced_capture") == 1
    assert survivors[-1].record.event_kind == "terminal_egress"

    inventory = contract_captures(
        instance,
        contract_digests=(
            capture_contract_digest(world.contract).tagged,
            capture_contract_digest(world.terminal_contract).tagged,
        ),
        budget=16,
    )
    assert inventory.complete
    assert {terminal_capture, source_capture} <= {item.digest for item in inventory.captures}
    verified = verify_accepted_capture(
        instance, instance.accepted_coordinate(), terminal_capture, access=_READ
    )
    assert not isinstance(verified, str)


def test_a_missing_run_does_not_evict_another_runs_positive_proof(world, monkeypatch):
    source, _terminal = _genuine(world)
    calls = _count_run_lookups(monkeypatch)
    with world.instance.capture_verification_request() as resolver:
        original = resolver.produced_capture(source, run_id=world.run_id)
        assert original
        assert resolver.produced_capture("sha256:" + "f" * 64, run_id="absent-run") == ()
        assert resolver.produced_capture(source, run_id=world.run_id) == original
    # The absent run is tried, caught up and tried again; the positive run is
    # never re-read just because an unrelated lookup needed another range.
    assert (calls["runs"], calls["journal"]) == (3, 0)


@pytest.mark.parametrize("change", ["unchanged", "erased_payload", "no_epoch"])
def test_inherited_memo_proof_epoch_binds_submit_and_settlement(world, monkeypatch, change):
    from dataclasses import replace

    from cruxible_client.contracts.proposal_models import ProposalReceiveLimits
    from cruxible_core.authoring.preflight import compute_preflight
    from cruxible_core.derived.derived_state import SnapshotTree
    from cruxible_core.proposals.prepared_evaluation import PreparedEvaluationScope
    from cruxible_core.service.evidence.capture_reads import (
        CaptureReadInvalid,
        verify_accepted_capture,
    )

    instance = world.instance
    capture, _terminal = _genuine(world)
    coordinator = _coordinator(instance)
    timestamp = "2026-09-02T13:00:00.000000Z"
    intent = coordinator.create(
        actor=_ACTOR,
        payload=_citing(capture, qualifier="memo epoch"),
        canonical_timestamp=timestamp,
    ).intent
    computed = compute_preflight(instance, intent=intent, actor=_ACTOR)
    assert computed.evaluation is not None and computed.evaluation.candidate is not None
    outcome = replace(computed.evaluation, tree=SnapshotTree(computed.evaluation.tree))
    current = instance.accepted_coordinate()
    adapter = instance.prepared_evaluations
    fields = dict(
        current=current,
        actor=_ACTOR,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/memo-epoch",
            proposed_base_oid=current.git_oid,
        ),
        limits=ProposalReceiveLimits(),
        timestamp=timestamp,
    )
    with instance.capture_verification_request() as resolver:
        assert not isinstance(
            verify_accepted_capture(instance, current, capture, access=_READ, captures=resolver),
            str,
        )
        memo = resolver.recall_verified(capture)
        assert memo is not None and memo.production_proven
        if change == "no_epoch":
            monkeypatch.setattr(resolver, "_capture_proof_epoch", lambda: None)
        scope = PreparedEvaluationScope(adapter, adapter.epoch, stable_run="successor-run")
        observed = scope.receipts(resolver)
        assert observed.recall_verified(capture) is memo
        if change == "no_epoch":
            assert scope.ineligible
            assert (
                scope.admitted(
                    outcome,
                    current=current,
                    actor_id=_ACTOR.actor_id,
                    timestamp=timestamp,
                    mandate_digest=None,
                    claim_type_expansions=(),
                )
                is None
            )
            scope.close()
            return
        # The entire admission read is a request memo hit. Any resolver call
        # would hide the missing epoch-only observation this regression covers.
        with monkeypatch.context() as hook:

            def unexpected(*args, **kwargs):
                pytest.fail("memo hit must not call a receipt resolver")

            hook.setattr(resolver, "producer_receipt", unexpected)
            hook.setattr(resolver, "produced_capture", unexpected)
            verified = verify_accepted_capture(
                instance,
                current,
                capture,
                access=_READ,
                captures=observed,
            )
            assert not isinstance(verified, str)
        assert len(scope._receipts) == 1
        assert next(iter(scope._receipts.values())).method == "epoch"
        scope.retain(outcome, operation=b"memo", **fields)
        tree = scope.submission_tree
        admission = scope.admitted(
            outcome,
            current=current,
            actor_id=_ACTOR.actor_id,
            timestamp=timestamp,
            mandate_digest=None,
            claim_type_expansions=(),
        )
        assert admission is not None
        if change == "erased_payload":
            payload = next(
                stored.record.payload_digest
                for stored in world.records
                if stored.record.event_kind == "produced_capture"
            )
            instance.body_store().erase(payload)
            # The same request must now refuse exactly like a new resolver.
            for source in (resolver, instance.capture_verification_context()):
                with pytest.raises(CaptureReadInvalid):
                    verify_accepted_capture(
                        instance, current, capture, access=_READ, captures=source
                    )
        taken = scope.take(owner=adapter, tree=tree, bodies=instance.body_store(), **fields)
        reused = admission.reusable(
            base=current,
            candidate=outcome.candidate,
            candidate_tree=outcome.tree,
            actor_id=_ACTOR.actor_id,
            mandate_digest=None,
            claim_type_expansions=(),
            bodies=instance.body_store(),
            query_facts_provider=None,
        )
        assert (taken is not None) == (change == "unchanged")
        assert (reused is not None) == (change == "unchanged")
        scope.close()
