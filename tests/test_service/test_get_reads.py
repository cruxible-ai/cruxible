"""``get`` resolves every reference form to one thing and answers values first."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.captures import (
    capture_contract_digest,
    foreign_source_capture_contract,
)
from cruxible_client.contracts.get_reads import (
    ByteRange,
    GetClaimCard,
    GetRequest,
    GetResult,
    GetSubjectCard,
)
from cruxible_client.contracts.public_names import public_name, stored_name
from cruxible_core.indexes.projection import AcceptedCoordinate
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.authoring.documents import (
    service_propose_playbill_document,
    service_store_playbill_body,
)
from cruxible_core.service.discovery import get as get_module
from cruxible_core.service.discovery.contract_names import CaptureContractNames
from cruxible_core.service.discovery.get import service_playbill_get
from cruxible_core.service.discovery.read_flags import verdict_flags
from cruxible_core.service.list_pages import ListCursorMismatch
from cruxible_core.service.read_refusals import ReadRefusalError
from cruxible_core.storage.cas import BodyAccessContext
from tests.core_support._knowledge_loop_support import EVALUATION_TIME, PREDICATE, seed_claims
from tests.support.evidence_files import remove_later
from tests.test_proposals.test_proposal_readmit import _accept, _shell

_ACCESS = BodyAccessContext(principal_id="reader", can_read_body=True)
_WHEN = datetime.fromisoformat(EVALUATION_TIME)
_SUBJECT = "project.work_item/wi-42"
_CONTRACT = foreign_source_capture_contract("fixture.work-items")
_CONTRACT_NAME = _CONTRACT.identity.qualified
_BODY = b"# Design\n\nThe body of the design document.\n"


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    root: Path = tmp_path_factory.mktemp("get-world")
    instance, owner = seed_claims(root)
    before = instance.accepted_coordinate()
    body = service_store_playbill_body(instance, content=_BODY).digest
    accepted = service_propose_playbill_document(
        instance,
        shell=_shell("design", body, title="Design"),
        actor_id="owner",
        proposal_name="get-design",
        timestamp="2026-08-16T20:30:00.000000Z",
    )
    _accept(instance, owner, accepted)
    # A Document named like the predicate leaf makes the bare name ambiguous.
    clash = service_propose_playbill_document(
        instance,
        shell=_shell("status", body, title="Status"),
        actor_id="owner",
        proposal_name="get-status",
        timestamp="2026-08-16T20:31:00.000000Z",
    )
    _accept(instance, owner, clash)
    pending = service_propose_playbill_document(
        instance,
        shell=_shell("pending", body, title="Pending"),
        actor_id="owner",
        proposal_name="get-pending",
        timestamp="2026-08-16T20:32:00.000000Z",
    )
    with instance.bind_accepted_projection(instance.accepted_coordinate()) as projection:
        claim_ids = {
            str(row["subject_path"]): str(row["identity"]).removeprefix("Claim:")
            for row in projection.typed.connection.execute(
                "SELECT identity, subject_path FROM claims"
            )
        }
    return {
        "instance": instance,
        "before": before,
        "claim": claim_ids[f"subjects/{_SUBJECT}.json"],
        "pending": pending.proposal.admission.proposal_id,
    }


def _get(instance: PlaybillInstance, ref: str, **fields: Any) -> GetResult:
    return service_playbill_get(
        instance,
        request=GetRequest(ref=ref, **{"evaluation_time": _WHEN, **fields}),
        access=_ACCESS,
    )


def _refusal(instance: PlaybillInstance, ref: str, **fields: Any) -> ReadRefusalError:
    with pytest.raises(ReadRefusalError) as caught:
        _get(instance, ref, **fields)
    return caught.value


def test_every_claim_reference_form_reads_the_same_values_first_card(world: dict[str, Any]) -> None:
    from cruxible_client.contracts.claim_handles import short_claim_id

    instance, claim = world["instance"], world["claim"]
    short = short_claim_id(claim)
    forms = (
        claim,
        f"Claim:{claim}",
        claim[:12],
        f"claims/{claim[4:6]}/{claim}.json",
    )
    cards = [_get(instance, form).card for form in forms]

    card = cards[0]
    assert isinstance(card, GetClaimCard)
    assert all(item == card for item in cards)
    assert card.claim == short
    assert card.subject == _SUBJECT
    assert (card.predicate, card.predicate_full) == ("status", PREDICATE)
    assert card.value == "ready"
    assert (card.verdict, card.status, card.revision) == ("supported", "accepted", 1)
    assert card.proposed_at is not None and card.contenders == () and card.flags == ()
    assert card.next[0] == f'cruxible_get(ref="{short}", detail="evidence")'
    # full_ids=True returns the full 32-hex Claim ID.
    full_card = _get(instance, claim, full_ids=True).card
    assert isinstance(full_card, GetClaimCard) and full_card.claim == claim
    # An ordinary supported Claim has nothing notable for `why` to explain:
    # it is not offered as a next step.
    assert not any('detail="why"' in step for step in card.next)
    subject = _get(instance, _SUBJECT).card
    assert isinstance(subject, GetSubjectCard)
    assert not any('detail="why"' in step for step in subject.next)


def test_next_steps_are_rendered_for_the_callers_surface(world: dict[str, Any]) -> None:
    from cruxible_client.contracts.claim_handles import short_claim_id

    instance, claim = world["instance"], world["claim"]
    short = short_claim_id(claim)

    cli = _get(instance, claim, surface="cli").card
    sdk = _get(instance, claim, surface="sdk").card

    assert cli is not None and cli.next[0] == f"cruxible get {short} --detail evidence"
    assert sdk is not None and sdk.next[0] == f'cx.get("{short}", detail="evidence")'


def _stated(rows: Any) -> list[Any]:
    """A card's rows without the work item's key Claim (its slug)."""

    return [row for row in rows if row.predicate != "slug"]


def test_a_subject_card_carries_its_claims_as_values(world: dict[str, Any]) -> None:
    instance = world["instance"]
    for form in (_SUBJECT, f"Subject:{_SUBJECT}", f"subjects/{_SUBJECT}.json"):
        result = _get(instance, form)
        card = result.card
        assert isinstance(card, GetSubjectCard)
        assert result.ref == _SUBJECT and result.kind == "subject"
        assert card.kind == "project.work_item" and card.lifecycle == "live"
        # Its key Claim (the slug core created it by) and its status.
        assert [(row.predicate, row.value, row.flags) for row in card.claims] == [
            ("slug", "wi-42", ()),
            ("status", "ready", ()),
        ]
        assert card.incoming_count == 0


def test_a_claim_type_card_names_evidence_by_contract_identity(world: dict[str, Any]) -> None:
    instance = world["instance"]
    for form in (PREDICATE, f"ClaimType:{PREDICATE}"):
        result = _get(instance, form)
        assert result.ref == f"ClaimType:{PREDICATE}"
        card = result.card
        assert card is not None and card.model_dump()["evidence"] == (_CONTRACT_NAME,)
        dumped = json.dumps(result.model_dump(mode="json")["card"])
        assert "sha256:" not in dumped
    card = _get(instance, f"ClaimType:{PREDICATE}").card
    assert card is not None
    fields = card.model_dump()
    assert fields["object"] == 'enum["blocked", "done", "ready"]' and fields["cardinality"] == "one"
    assert fields["live_claims"] == 2 and "description" not in card.model_dump(mode="json")


def test_an_unresolvable_digest_rule_shows_unresolved_not_the_digest(
    world: dict[str, Any],
) -> None:
    instance = world["instance"]
    names = CaptureContractNames(instance, instance.accepted_coordinate())

    assert names.name("sha256:" + "a" * 64) == "unresolved:aaaaaaaaaaaa"


def test_a_capture_contract_card_names_its_version_and_admitting_claim_types(
    world: dict[str, Any],
) -> None:
    instance = world["instance"]
    result = _get(instance, _CONTRACT_NAME)
    card = result.card
    assert card is not None
    fields = card.model_dump()
    assert fields["version"] == 1 and fields["lifecycle"] == "live"
    assert fields["admitted_by"] == (PREDICATE,)
    assert fields["captures"]["source_kinds"] == ["external"]
    assert "sources" not in fields["captures"]
    assert "evidence_kinds" not in fields["captures"]


def test_evidence_names_each_capture_by_contract_identity_and_version(
    world: dict[str, Any],
) -> None:
    instance, claim = world["instance"], world["claim"]
    evidence = _get(instance, claim, detail="evidence").evidence
    assert evidence is not None

    (capture,) = evidence.captures
    assert capture.contract == _CONTRACT_NAME
    assert capture.version == 1
    assert capture.source == "fixture.work-items"
    assert capture.status == "admitted"
    # The CAP- handle a card prints; get and read_capture both accept it.
    assert capture.capture.startswith("CAP-") and len(capture.capture) == len("CAP-") + 12
    assert capture.citation_id is not None and capture.citation_id.startswith("sha256:")
    digest = capture_contract_digest(_CONTRACT).tagged
    assert digest not in json.dumps(evidence.model_dump(mode="json"))
    # The passage the Claim cites, as proposal review shows it, in JSON and text.
    assert capture.passage == "status: ready" and not capture.passage_truncated
    from cruxible_client.contracts.get_text import render_get

    text = render_get(_get(instance, claim, detail="evidence"))
    assert text is not None and "\n  | status: ready" in text
    expected_prefix = capture.citation_id.removeprefix("sha256:")[:12]
    assert f"capture {capture.capture}  citation={expected_prefix}" in text


def test_why_history_and_proof_reuse_todays_services(world: dict[str, Any]) -> None:
    instance, claim = world["instance"], world["claim"]

    why = _get(instance, claim, detail="why").why
    proof = _get(instance, claim, detail="proof").proof
    history = _get(instance, claim, detail="history").history
    subject_why = _get(instance, _SUBJECT, detail="why").why

    assert why is not None and why["tag"].startswith("cruxible-claim-explanation-")
    assert proof is not None and proof["tag"] == "playbill-claim-read-v2"
    assert subject_why is not None and subject_why["tag"] == "playbill-explain-v1"
    assert history is not None
    (revision,) = history.revisions
    assert (revision.revision, revision.value, revision.actor) == (1, "ready", "owner")
    assert revision.lifecycle == "live"


def test_a_document_reads_as_metadata_then_body_by_range(world: dict[str, Any]) -> None:
    instance = world["instance"]
    card = _get(instance, "Document:design").card
    assert card is not None
    assert card.model_dump()["size"] == len(_BODY)
    assert _get(instance, "document:design").card == card

    whole = _get(instance, "Document:design", detail="body").body
    part = _get(instance, "Document:design", detail="body", range=ByteRange(start=2, end=8)).body
    assert whole is not None and whole.text == _BODY.decode()
    assert part is not None and part.text == _BODY[2:8].decode()
    assert (part.range.start, part.range.end, part.size) == (2, 8, len(_BODY))
    history = _get(instance, "Document:design", detail="history").history
    assert history is not None and len(history.revisions) == 1
    # The body names its whole digest, which proof's facts carry too.
    proof = _get(instance, "Document:design", detail="proof").proof
    assert whole.body_digest == part.body_digest
    assert whole.body_digest in json.dumps(proof)


def test_a_document_explains_why_as_explain_did(world: dict[str, Any]) -> None:
    from cruxible_client.contracts.semantic import SemanticAddress
    from cruxible_core.service.discovery.explain import service_explain_playbill_subject
    from cruxible_core.service.discovery.get import resolve_get_ref
    from cruxible_core.service.read_refusals import resolve_read_coordinate

    instance = world["instance"]
    result = _get(instance, "Document:design", detail="why")
    coordinate = resolve_read_coordinate(instance, None)
    resolved = resolve_get_ref(instance, coordinate, "Document:design")
    expected = service_explain_playbill_subject(
        instance,
        subject=SemanticAddress.whole_artifact(resolved.path or ""),
        at=result.accepted_coordinate
        or _get(instance, "Document:design", detail="proof").accepted_coordinate,  # type: ignore[arg-type]
        detail="summary",
        access=_ACCESS,
    )
    assert result.why == expected.model_dump(mode="json")


def test_a_body_over_the_cap_refuses_with_the_range_repair(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = world["instance"]
    monkeypatch.setattr(get_module, "GET_BODY_DEFAULT_MAX_BYTES", 10)

    refused = _refusal(instance, "Document:design", detail="body")

    assert refused.error_code == "cruxible.get.body_too_large"
    assert refused.repair is not None
    assert refused.repair.arguments == {
        "ref": "Document:design",
        "detail": "body",
        "range": "0:10",
    }
    assert "range=" in str(refused)
    beyond = _refusal(
        instance, "Document:design", detail="body", range=ByteRange(start=999, end=1000)
    )
    assert beyond.error_code == "cruxible.get.range_out_of_bounds"


def test_wrong_names_refuse_with_the_nearest_names(world: dict[str, Any]) -> None:
    instance = world["instance"]

    subject = _refusal(instance, "project.work_item/wi-4")
    predicate = _refusal(instance, "ClaimType:project.work_item.statu")
    kind = _refusal(instance, "project.work_iten/wi-42")
    unknown = _refusal(instance, "no_such_thing_anywhere")

    assert subject.error_code == "cruxible.get.ref_not_found"
    assert subject.http_status == 404
    assert "project.work_item/wi-42" in subject.candidates
    assert predicate.candidates[0] == f"ClaimType:{PREDICATE}"
    assert kind.candidates == ("project.work_item",)
    # A typo in a short name still finds the predicate by its last segment.
    assert f"ClaimType:{PREDICATE}" in _refusal(instance, "statu").candidates
    assert unknown.candidates == () and unknown.repair is not None
    assert unknown.repair.operation == "cruxible.orient"


def test_an_ambiguous_name_refuses_listing_every_candidate(world: dict[str, Any]) -> None:
    refused = _refusal(world["instance"], "status")

    assert refused.error_code == "cruxible.get.ref_ambiguous"
    assert refused.http_status == 409
    assert set(refused.candidates) == {f"ClaimType:{PREDICATE}", "Document:status"}


def test_a_detail_that_does_not_apply_refuses_naming_the_ones_that_do(
    world: dict[str, Any],
) -> None:
    refused = _refusal(world["instance"], "Document:design", detail="evidence")

    assert refused.error_code == "cruxible.get.detail_unsupported"
    assert refused.context["allowed"] == ["summary", "why", "history", "proof", "body"]


def test_evidence_on_a_subject_groups_live_claim_citations_by_capture(
    world: dict[str, Any],
) -> None:
    """`get SUBJECT --detail evidence` returns Capture-grouped bounded evidence."""
    from cruxible_client.contracts.get_reads import GetSubjectEvidence
    from cruxible_client.contracts.get_text import render_get

    result = _get(world["instance"], _SUBJECT, detail="evidence", surface="cli")
    assert result.kind == "subject"
    assert isinstance(result.evidence, GetSubjectEvidence)
    assert result.evidence.subject == _SUBJECT
    assert result.evidence.claims_total >= 2
    assert result.evidence.captures_total >= 1
    assert any(
        item.origin == "independent" and item.contract == _CONTRACT_NAME and "status" in item.fields
        for item in result.evidence.captures
    )
    rendered = render_get(result)
    assert rendered is not None
    assert "fields=" in rendered
    # Other unsupported kinds keep the plain refusal.
    other = _refusal(world["instance"], "Document:design", detail="evidence")
    assert other.error_code == "cruxible.get.detail_unsupported"
    assert "per Claim" not in str(other)


def test_a_proposal_reads_by_id_prefix_with_its_next_step(world: dict[str, Any]) -> None:
    instance, proposal = world["instance"], world["pending"]
    result = _get(instance, proposal[:20])
    card = result.card
    assert result.kind == "proposal" and card is not None
    fields = card.model_dump()
    assert fields["proposal"] == proposal
    assert fields["status"] == "open" and fields["verdict"] == "candidate"
    assert {"path": "documents/pending.json", "change": "create"} in [
        dict(item) for item in fields["changes"]
    ]
    assert fields["next"] == (f'cruxible_proposal_review(proposal_id="{proposal}")',)


def test_a_refused_proposal_card_carries_its_refusal_and_no_dead_next_step(
    tmp_path: Path,
) -> None:
    """get is the one proposal read: a refusal's code, message and repair are on the card."""

    import json

    from cruxible_client.contracts.canonical import canonical_bytes
    from cruxible_client.contracts.claim_types import claim_type_path
    from cruxible_client.contracts.repairs import HandEditRepair, RepairOperation
    from cruxible_core.proposals.proposals import AuthenticatedActor, ProposalAdmissionRequest
    from tests.core_support._support import initialize_local
    from tests.test_claims.test_claim_types import literal_claim_type

    instance, _owner = initialize_local(tmp_path)
    payload = literal_claim_type().model_dump(mode="json")
    payload["evidence_freshness"] = {
        "tag": "playbill-claim-evidence-freshness-v1",
        "stale_after": {"tag": "playbill-duration-v1", "microseconds": 0},
    }
    base = instance.accepted_coordinate()
    tree = instance.tree_at(base.git_oid)
    tree[claim_type_path(literal_claim_type().predicate)] = canonical_bytes(payload) + b"\n"
    refused = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="owner"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/invalid-freshness",
            proposed_base_oid=base.git_oid,
        ),
        candidate_tree=tree,
        timestamp="2026-08-24T21:00:00.000000Z",
    )
    proposal_id = refused.admission.proposal_id

    for surface in ("cli", "mcp", "sdk"):
        card = service_playbill_get(
            instance,
            request=GetRequest(ref=proposal_id, evaluation_time=_WHEN, surface=surface),
            access=_ACCESS,
        ).card
        assert card is not None
        fields = card.model_dump()
        assert fields["reason"] == "refused"
        (diagnostic,) = card.refusal  # type: ignore[union-attr]
        assert diagnostic.code == "cruxible.claim_type.freshness_horizon_invalid"
        assert diagnostic.message
        assert isinstance(diagnostic.repair, RepairOperation | HandEditRepair)
        # The refusal is on the card: no step names the cut refusal read.
        assert fields["next"] == ()
        assert "refusal" not in json.dumps(fields["next"])


def test_at_reads_an_earlier_generation_by_git_oid(world: dict[str, Any]) -> None:
    instance, before = world["instance"], world["before"]

    earlier = _get(instance, "Document:design", at=None)
    assert earlier.coordinate.git_oid == instance.accepted_coordinate().git_oid[:12]
    refused = _refusal(instance, "Document:design", at=before.git_oid)
    assert refused.error_code == "cruxible.get.ref_not_found"
    at_before = _get(
        instance,
        _SUBJECT,
        at=AcceptedCoordinate.from_internal(before).model_dump(mode="json"),
    )
    assert at_before.coordinate.git_oid == before.git_oid[:12]
    bogus = _refusal(instance, _SUBJECT, at="0" * 40)
    assert bogus.error_code == "cruxible.read.coordinate_not_accepted"


def test_flags_come_from_the_verdict_and_slot_status() -> None:
    assert verdict_flags("supported", "accepted", held=False) == ()
    assert verdict_flags("stale_evidence", "conflicted", held=True) == (
        "stale",
        "contested",
        "unsure_hold",
    )
    assert verdict_flags("contradicted", "overturned", held=False) == ("contradicted",)
    # A Claim whose own evidence both supports and contradicts it is contested
    # on every verb, even though resolution refuses it rather than conflicting.
    assert verdict_flags("unresolved", "refused") == ("contested",)


# -- identity evidence rules (ClaimType v6 and succession) -------------------------


def test_contract_succession_reads_by_identity_and_version(tmp_path: Path) -> None:
    from cruxible_client.contracts.captures import render_capture_contract
    from tests.test_claims.test_identity_evidence_rules import (
        CONTRACT_PATH,
        IDENTITY,
        ORIGINAL,
        _successor,
        _v6_type,
        _World,
    )
    from tests.test_claims.test_identity_evidence_rules import PREDICATE as V6_PREDICATE
    from tests.test_claims.test_superseded_contract_reads import _observe

    world = _World(tmp_path)
    world.seed(_v6_type())
    first = _observe(world, b"status: ready")
    tree = world.tree()
    tree[CONTRACT_PATH] = render_capture_contract(_successor(ORIGINAL))
    world.accept(tree, name="improve-contract")
    _observe(world, b"status: done", revises=first)
    instance = world.instance

    evidence = _get(instance, first, detail="evidence").evidence
    claim_type = _get(instance, V6_PREDICATE).card
    contract = _get(instance, IDENTITY.qualified).card
    history = _get(instance, IDENTITY.qualified, detail="history").history

    assert evidence is not None
    assert sorted((item.contract, item.version) for item in evidence.captures) == [
        (IDENTITY.qualified, 1),
        (IDENTITY.qualified, 2),
    ]
    assert claim_type is not None and claim_type.model_dump()["evidence"] == (IDENTITY.qualified,)
    assert contract is not None and contract.model_dump()["version"] == 2
    assert contract.model_dump()["admitted_by"] == (V6_PREDICATE,)
    # Newest first; revision numbers count from the oldest.
    assert history is not None and [item.revision for item in history.revisions] == [2, 1]
    assert _get(instance, first, detail="proof").proof is not None
    assert _get(instance, first, detail="why").why is not None


def test_an_identity_rule_names_the_contract_on_the_card(tmp_path: Path) -> None:
    from tests.test_claims.test_identity_evidence_rules import (
        IDENTITY,
        PREDICATE,
        _v6_type,
        _World,
    )

    world = _World(tmp_path)
    world.seed(_v6_type())

    card = _get(world.instance, f"ClaimType:{PREDICATE}").card

    assert card is not None and card.model_dump()["evidence"] == (IDENTITY.qualified,)


def test_a_family_rule_names_the_family_on_the_card(tmp_path: Path) -> None:
    from cruxible_client.contracts.policies import ClaimEvidenceAdmissionRule
    from tests.test_claims.test_identity_evidence_rules import PREDICATE, _rules_type, _World

    world = _World(tmp_path)
    family_rule = ClaimEvidenceAdmissionRule(
        rule_id="workspace",
        claim_roles=("normative", "observation"),
        capture_contract_families=("workspace_file",),
        admission="direct",
        subject_binding="exact_claim_subject",
    )
    world.seed(_rules_type(family_rule))

    card = _get(world.instance, f"ClaimType:{PREDICATE}").card

    assert card is not None
    (rule,) = card.model_dump()["evidence_rules"]
    assert rule["families"] == ("workspace_file",)
    assert rule["contracts"] == ()


def test_an_unsure_attestation_with_nothing_to_hold_shows_no_hold(tmp_path: Path) -> None:
    from datetime import timedelta

    from tests.test_integration.test_next_closed_loop import EVALUATION_TIME as LATER
    from tests.test_integration.test_next_closed_loop import _current_claim
    from tests.test_integration.test_next_holds import _attest, _next

    instance, owner = seed_claims(tmp_path)
    claim = _current_claim(instance)
    _attest(instance, owner, claim, tmp_path, at=LATER - timedelta(minutes=1))

    card = service_playbill_get(
        instance,
        request=GetRequest(ref=claim.identity.name, evaluation_time=LATER),
        access=_ACCESS,
    ).card

    # next parks no row for a supported Claim, so there is no hold to show.
    assert _next(instance).status.held == 0
    assert isinstance(card, GetClaimCard) and card.flags == ()


def test_a_contested_slot_shows_every_live_value_with_the_contested_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_client.contracts.claims import claim_statement_digest
    from tests.core_support._claim_authoring_support import (
        ExistingStatementHandoffV1,
        service_propose_playbill_claim,
    )
    from tests.core_support._knowledge_loop_support import activate, authoring
    from tests.test_integration.test_next_closed_loop import EVALUATION_TIME as LATER
    from tests.test_integration.test_next_closed_loop import _current_claim

    instance, owner = seed_claims(tmp_path)
    first = _current_claim(instance)
    activate(
        instance,
        owner,
        service_propose_playbill_claim(
            instance,
            authoring=authoring("wi-42", "blocked", with_claim_type=False).model_copy(
                update={
                    "existing_statement_handoffs": (
                        ExistingStatementHandoffV1(
                            statement_digest=claim_statement_digest(first.statement).tagged,
                            disposition="contradict",
                        ),
                    )
                }
            ),
            actor_id="owner",
            proposal_name="get-conflict",
            timestamp="2026-08-24T17:00:03.000000Z",
        ),
    )

    # Before the contender's evidence is observed, resolution still selects one.
    resolved = _get(instance, _SUBJECT).card
    assert isinstance(resolved, GetSubjectCard)
    assert [(row.value, row.flags) for row in _stated(resolved.claims)] == [("ready", ())]
    subject = _get(instance, _SUBJECT, evaluation_time=LATER).card
    claim = _get(instance, first.identity.name, evaluation_time=LATER).card

    assert isinstance(subject, GetSubjectCard)
    (row,) = _stated(subject.claims)
    assert sorted(row.value) == ["blocked", "ready"]
    assert "contested" in row.flags
    assert isinstance(claim, GetClaimCard)
    assert "contested" in claim.flags
    assert [item.value for item in claim.contenders] == ["blocked"]
    # Contested is exactly the kind of notable state `why` explains: offered
    # here, where the plain-supported card above withholds it.
    assert any('detail="why"' in step for step in claim.next)
    assert any('detail="why"' in step for step in subject.next)

    # A cut contender in a multi-value Subject row must point to that Claim,
    # not the Subject (which has no evidence detail) or the short winning Claim.
    original = get_module._claim_value
    monkeypatch.setattr(
        get_module,
        "_claim_value",
        lambda row: "long " * 500 if row.claim_id != first.identity.name else original(row),
    )
    subject = _get(instance, _SUBJECT, evaluation_time=LATER).card
    claim = _get(instance, first.identity.name, evaluation_time=LATER).card
    assert isinstance(subject, GetSubjectCard)
    assert isinstance(claim, GetClaimCard)
    contender = claim.contenders[0].claim
    expected = f'cruxible_get(ref="{contender}", detail="evidence")'
    assert expected in subject.next
    assert claim.next[1] == expected


def _contend(instance: PlaybillInstance, owner: Any, against: Any, value: str, name: str) -> None:
    from cruxible_client.contracts.claims import claim_statement_digest
    from tests.core_support._claim_authoring_support import (
        ExistingStatementHandoffV1,
        service_propose_playbill_claim,
    )
    from tests.core_support._knowledge_loop_support import activate, authoring

    activate(
        instance,
        owner,
        service_propose_playbill_claim(
            instance,
            authoring=authoring("wi-42", value, with_claim_type=False).model_copy(
                update={
                    "existing_statement_handoffs": (
                        ExistingStatementHandoffV1(
                            statement_digest=claim_statement_digest(against.statement).tagged,
                            disposition="contradict",
                        ),
                    )
                }
            ),
            actor_id="owner",
            proposal_name=name,
            timestamp="2026-08-24T17:00:03.000000Z",
        ),
    )


def test_a_new_contender_ends_the_unsure_hold_exactly_as_next_decides(tmp_path: Path) -> None:
    from datetime import timedelta

    from tests.test_integration.test_next_closed_loop import EVALUATION_TIME as LATER
    from tests.test_integration.test_next_closed_loop import _current_claim
    from tests.test_integration.test_next_holds import _all_claims, _attest, _next, _rows

    instance, owner = seed_claims(tmp_path)
    first = _current_claim(instance)
    _contend(instance, owner, first, "blocked", "hold-conflict")
    contenders = [
        claim
        for claim in _all_claims(instance)
        if claim.statement.subject.artifact_path.endswith("wi-42.json")
        and not claim.statement.predicate.endswith(".slug")
    ]
    for offset, claim in enumerate(contenders):
        _attest(instance, owner, claim, tmp_path, at=LATER - timedelta(minutes=2 - offset))

    def flags() -> tuple[str, ...]:
        card = _get(instance, first.identity.name, evaluation_time=LATER).card
        assert isinstance(card, GetClaimCard)
        return card.flags

    assert not _rows(_next(instance), "claim_conflicted")
    assert "unsure_hold" in flags()

    # A contender nobody examined brings the conflict back; the flag follows next.
    _contend(instance, owner, contenders[-1], "done", "hold-conflict-new")
    assert _rows(_next(instance), "claim_conflicted")
    assert "unsure_hold" not in flags()


def test_a_held_stale_dependency_shows_the_unsure_hold_next_parks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import timedelta

    from cruxible_core.service.discovery import next as next_module
    from tests.test_integration.test_next_closed_loop import EVALUATION_TIME as LATER
    from tests.test_integration.test_next_closed_loop import _current_claim
    from tests.test_integration.test_next_holds import _attest, _next, _rows

    instance, owner = seed_claims(tmp_path)
    source = _current_claim(instance)
    dependent = _current_claim(instance, subject_id="wi-43")

    def flags() -> tuple[str, ...]:
        card = _get(instance, dependent.identity.name, evaluation_time=LATER).card
        assert isinstance(card, GetClaimCard)
        return card.flags

    # The dependent records an earlier version of the source as its backing
    # input; everything else -- the Claims, the attestation store, the hold
    # coverage -- is the instance's own.
    earlier = "sha256:" + "0" * 64

    def with_input(claim: Any) -> Any:
        if claim.identity.qualified != dependent.identity.qualified:
            return claim
        backing = claim.backing.model_copy(update={"input_claim_digests": (earlier,)})
        return claim.model_copy(update={"backing": backing})

    def recorded(facts: Any) -> Any:
        rows = []
        for row in facts.claims:
            claim = with_input(row.accepted.claim)
            if claim is not row.accepted.claim:
                row = row.model_copy(
                    update={"accepted": row.accepted.model_copy(update={"claim": claim})}
                )
            rows.append(row)
        return facts.model_copy(update={"claims": tuple(rows)})

    real_facts = next_module.build_accepted_query_facts
    real_read = next_module._AcceptedQueryFactsRead.build
    real_lineages = next_module._bounded_claim_lineages
    real_dependencies = next_module._claim_dependency_items

    def dependencies(*args: Any, claims: Any = None, **kwargs: Any) -> Any:
        # The fold first asks the parsed population whether any Claim consumes
        # another; the recorded input must be visible there as well as in facts.
        if claims is not None:
            claims = tuple(with_input(claim) for claim in claims)
        return real_dependencies(*args, claims=claims, **kwargs)

    def lineages(*args: Any, **kwargs: Any) -> Any:
        found, incomplete = real_lineages(*args, **kwargs)
        return {
            path: (*digests, earlier) if path.endswith(f"{source.identity.name}.json") else digests
            for path, digests in found.items()
        }, incomplete

    monkeypatch.setattr(
        next_module,
        "build_accepted_query_facts",
        lambda *args, **kwargs: recorded(real_facts(*args, **kwargs)),
    )
    monkeypatch.setattr(
        next_module._AcceptedQueryFactsRead,
        "build",
        lambda self, **kwargs: recorded(real_read(self, **kwargs)),
    )
    monkeypatch.setattr(next_module, "_bounded_claim_lineages", lineages)
    monkeypatch.setattr(next_module, "_claim_dependency_items", dependencies)

    (row,) = _rows(_next(instance), "claim_dependency_stale")
    assert row.subject_identity == "project.work_item/wi-43#status"
    assert row.related_identities == ("project.work_item/wi-42#status",)
    assert "unsure_hold" not in flags()

    # An examined unsure attestation on the dependent parks the row in next, and
    # get shows the same hold rather than deciding from fewer row families.
    _attest(instance, owner, dependent, tmp_path, at=LATER - timedelta(minutes=1))
    parked = _next(instance)
    assert not _rows(parked, "claim_dependency_stale")
    assert parked.status.held >= 1
    assert "unsure_hold" in flags()
    # The hold is the dependent's; its upstream input is not held by it.
    card = _get(instance, source.identity.name, evaluation_time=LATER).card
    assert isinstance(card, GetClaimCard) and "unsure_hold" not in card.flags


@pytest.mark.parametrize("missing", ("admission", "evaluation", "candidate"))
def test_a_partial_proposal_reads_as_incomplete_not_an_integrity_error(
    tmp_path: Path, missing: str
) -> None:
    from cruxible_client.contracts.proposal_models import ProposalWithdrawalRecord
    from tests.core_support._support import initialize_local
    from tests.test_proposals.test_grouped_proposal_notes import _submit

    instance, _ = initialize_local(tmp_path)
    partial = _submit(instance, "partial")
    proposal_id = partial.admission.proposal_id
    evidence = instance.proposal_evidence()
    if missing == "admission":
        evidence.write_withdrawal(
            ProposalWithdrawalRecord(
                proposal_id=proposal_id,
                actor_id="owner",
                reason="retain this row",
                withdrawn_at="2026-08-11T12:31:00.000000Z",
            )
        )
        evidence.index.locate(evidence, proposal_id)
        path = evidence.proposals / f"{proposal_id.removeprefix('sha256:')}.json"
    elif missing == "evaluation":
        path = evidence.root / evidence.index.locate(evidence, proposal_id)["evaluation_path"]
    else:
        path = (
            evidence.candidates
            / f"{partial.candidate.candidate_digest.removeprefix('sha256:')}.json"
        )
    remove_later(path)

    for ref in (proposal_id, proposal_id[:20], f"Proposal:{proposal_id}"):
        result = _get(instance, ref)
        card = result.card
        assert result.kind == "proposal" and card is not None
        fields = card.model_dump()
        assert fields["status"] == "incomplete"
        assert fields["incomplete"] == (f"missing_{missing}",)
        assert fields["next"] == ()
    proof = _get(instance, proposal_id, detail="proof").proof
    assert proof is not None
    assert proof["status"]["incomplete_reasons"] == [f"missing_{missing}"]
    assert (proof.get("admission") is None) == (missing == "admission")


def test_an_empty_document_reads_as_an_empty_body(tmp_path: Path) -> None:
    from tests.core_support._support import initialize_local

    instance, owner = initialize_local(tmp_path)
    body = service_store_playbill_body(instance, content=b"").digest
    _accept(
        instance,
        owner,
        service_propose_playbill_document(
            instance,
            shell=_shell("empty", body, title="Empty"),
            actor_id="owner",
            proposal_name="get-empty",
            timestamp="2026-08-16T20:30:00.000000Z",
        ),
    )

    whole = _get(instance, "Document:empty", detail="body").body
    ranged = _get(instance, "Document:empty", detail="body", range=ByteRange(start=0, end=10)).body
    beyond = _refusal(instance, "Document:empty", detail="body", range=ByteRange(start=5, end=10))

    for read in (whole, ranged):
        assert read is not None and read.size == 0
        assert read.text == "" and read.range is None
    assert beyond.error_code == "cruxible.get.range_out_of_bounds"


def test_a_proposal_is_read_only_at_the_current_head(world: dict[str, Any]) -> None:
    instance, proposal, before = world["instance"], world["pending"], world["before"]
    head = instance.accepted_coordinate()

    refused = _refusal(instance, proposal, at=before.git_oid)
    at_head = _get(instance, proposal, at=head.git_oid, detail="proof")

    assert refused.error_code == "cruxible.get.historical_read_unsupported"
    assert refused.repair is not None and refused.repair.arguments == {
        "ref": f"Proposal:{proposal}"
    }
    assert at_head.coordinate.git_oid == head.git_oid[:12]
    assert at_head.accepted_coordinate is not None
    assert at_head.accepted_coordinate.git_oid == head.git_oid
    # One generation per response: the proof carries no other accepted coordinate.
    assert "accepted_coordinate" not in json.dumps(at_head.proof)


# -- card shape: long values, row claims, paged history, compact coordinate ----------


def test_a_summary_card_cuts_a_long_value_and_evidence_reads_it_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_client.contracts.read_values import (
        GET_SUMMARY_TEXT_MAX_CHARS,
        TruncatedText,
        WholeValueRead,
    )

    instance, _owner = seed_claims(tmp_path)
    long_value = "note " * 500
    # The fixture ClaimType is an enum, so stand a long note in for its value.
    monkeypatch.setattr(get_module, "_artifact_value", lambda _claim: long_value)
    monkeypatch.setattr(get_module, "_claim_value", lambda _row: long_value)

    subject = _get(instance, _SUBJECT).card
    assert isinstance(subject, GetSubjectCard)
    (row,) = _stated(subject.claims)
    assert isinstance(row.claim, str)
    head = instance.accepted_coordinate().git_oid
    cut = TruncatedText(
        truncated=True,
        preview=long_value[:GET_SUMMARY_TEXT_MAX_CHARS],
        length=len(long_value),
        read_whole=WholeValueRead(ref=row.claim, at=head),
    )
    assert row.value == cut
    assert row.model_dump(mode="json")["value"] == {
        "truncated": True,
        "preview": long_value[:GET_SUMMARY_TEXT_MAX_CHARS],
        "length": len(long_value),
        "read_whole": {"ref": row.claim, "detail": "evidence", "at": head},
    }
    assert f'cruxible_get(ref="{row.claim}", detail="evidence")' in subject.next
    claim = _get(instance, row.claim).card
    assert isinstance(claim, GetClaimCard) and claim.value == cut

    assert claim.next[0] in subject.next
    history = _get(instance, row.claim, detail="history").history
    assert history is not None
    assert history.revisions[0].next[0].startswith(claim.next[0][:-1] + ", at=")

    evidence = _get(instance, row.claim, detail="evidence").evidence
    assert evidence is not None and evidence.value == long_value


def test_summary_value_cuts_only_long_strings() -> None:
    from cruxible_client.contracts.read_values import (
        GET_SUMMARY_TEXT_MAX_CHARS,
        ShownObject,
        TruncatedText,
        summary_value,
    )

    edge = "x" * GET_SUMMARY_TEXT_MAX_CHARS
    assert summary_value(edge) == edge
    # An object value is shown whole and wrapped; nothing inside it is cut.
    assert summary_value(["ready", 3, {"k": edge + "y"}]) == [
        "ready",
        3,
        ShownObject(object={"k": edge + "y"}),
    ]
    assert summary_value([edge + "y"]) == [
        TruncatedText(truncated=True, preview=edge, length=GET_SUMMARY_TEXT_MAX_CHARS + 1)
    ]


def test_a_cut_value_round_trips_as_truncated_text_and_short_values_stay_themselves() -> None:
    """The wire carries a declared preview; parsing it back never yields a loose dict."""

    from cruxible_client.contracts.compact_query import QueryClaimValue
    from cruxible_client.contracts.read_values import (
        GET_SUMMARY_TEXT_MAX_CHARS,
        ShownObject,
        TruncatedText,
        summary_value,
    )

    long_y = GET_SUMMARY_TEXT_MAX_CHARS + 400
    long_z = GET_SUMMARY_TEXT_MAX_CHARS + 100
    item = QueryClaimValue(
        claim="CLM-1",
        value=summary_value("y" * long_y),
        verdict="supported",
        status="accepted",
        role="observation",
        subject="project.work_item/wi-1",
        predicate="project.work_item.note",
    )
    again = QueryClaimValue.model_validate_json(item.model_dump_json())
    assert isinstance(again.value, TruncatedText)
    assert (again.value.preview, again.value.length) == (
        "y" * GET_SUMMARY_TEXT_MAX_CHARS,
        long_y,
    )

    decimal = ShownObject(object={"$decimal": "0.1"})
    for shown in ("ready", 3, 1.5, True, None, ["a", 2], decimal):
        wire = item.model_copy(update={"value": shown}).model_dump_json()
        parsed = QueryClaimValue.model_validate_json(wire).value
        assert parsed == shown and type(parsed) is type(shown)
    listed = QueryClaimValue.model_validate_json(
        item.model_copy(update={"value": summary_value(["short", "z" * long_z])}).model_dump_json()
    ).value
    assert isinstance(listed, list) and listed[0] == "short"
    assert isinstance(listed[1], TruncatedText) and listed[1].length == long_z


def test_subject_rows_name_the_claim_behind_each_value(world: dict[str, Any]) -> None:
    from cruxible_client.contracts.claim_handles import short_claim_id

    card = _get(world["instance"], _SUBJECT).card

    assert isinstance(card, GetSubjectCard)
    assert [(row.claim, row.value) for row in _stated(card.claims)] == [
        (short_claim_id(world["claim"]), "ready")
    ]


def test_history_pages_newest_first_with_a_bound_cursor(tmp_path: Path) -> None:
    from tests.test_claims.test_identity_evidence_rules import _v6_type, _World
    from tests.test_claims.test_superseded_contract_reads import _observe

    world = _World(tmp_path)
    world.seed(_v6_type())
    first = _observe(world, b"status: ready")
    _observe(world, b"status: done", revises=first)
    _observe(world, b"status: blocked", revises=first)
    instance = world.instance

    whole = _get(instance, first, detail="history")
    assert whole.history is not None and whole.truncated is False and whole.next_cursor is None
    sequences = [item.sequence for item in whole.history.revisions]
    assert len(sequences) == 3 and sequences == sorted(sequences, reverse=True)
    assert [item.revision for item in whole.history.revisions] == [3, 2, 1]

    pages: list[int] = []
    cursor: str | None = None
    while True:
        page = _get(
            instance, first, detail="history", limit=1, cursor=cursor, at=whole.coordinate.git_oid
        )
        assert page.history is not None and len(page.history.revisions) == 1
        pages.extend(item.sequence for item in page.history.revisions)
        if not page.truncated:
            assert page.next_cursor is None
            break
        cursor = page.next_cursor
        assert cursor is not None
    assert pages == sequences

    first_page = _get(instance, first, detail="history", limit=1)
    assert first_page.next_cursor is not None
    # A cursor continues only the listing it was cut from.
    with pytest.raises(ListCursorMismatch):
        _get(instance, "project.work_item/wi-42", detail="history", cursor=first_page.next_cursor)
    with pytest.raises(
        ValueError,
        match="page detail=.history., .incoming., .pairs., .runs., .notes. or .backlinks",
    ):
        GetRequest(ref=first, limit=5)


def test_a_summary_names_its_coordinate_compactly_and_proof_in_full(
    world: dict[str, Any],
) -> None:
    instance = world["instance"]
    head = instance.accepted_coordinate()
    generation = len(instance.accepted_history()) - 1

    summary = _get(instance, _SUBJECT)
    assert summary.coordinate.model_dump() == {
        "git_oid": head.git_oid[:12],
        "generation": generation,
    }
    assert summary.accepted_coordinate is None
    dumped = summary.model_dump(mode="json")
    assert "accepted_coordinate" not in dumped
    assert "semantic_root" not in json.dumps(dumped)

    proof = _get(instance, _SUBJECT, detail="proof")
    assert proof.accepted_coordinate is not None
    assert proof.accepted_coordinate.git_oid == head.git_oid
    asked = _get(instance, _SUBJECT, full_coordinate=True)
    assert asked.accepted_coordinate == proof.accepted_coordinate


@pytest.mark.parametrize("long_value", ["x" * 300, "earlier note " * 100])
def test_history_evidence_suggestions_read_the_cut_revision_not_the_latest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, long_value: str
) -> None:
    import shlex

    from tests.test_claims.test_identity_evidence_rules import _v6_type, _World
    from tests.test_claims.test_superseded_contract_reads import _observe

    world = _World(tmp_path)
    world.seed(_v6_type())
    claim = _observe(world, b"status: ready")
    _observe(world, b"status: done", revises=claim, value="done")
    monkeypatch.setattr(
        get_module,
        "_artifact_value",
        lambda item: long_value if item.lifecycle.predecessor_digest is None else "done",
    )
    from cruxible_client.contracts.claim_handles import short_claim_id

    short = short_claim_id(claim)
    history = _get(world.instance, claim, detail="history", surface="cli").history
    assert history is not None
    current, old = history.revisions
    assert current.value == "done" and current.next == ()
    (step,) = old.next
    args = shlex.split(step)
    assert args[:5] == ["cruxible", "get", short, "--detail", "evidence"]
    assert args[5] == "--at"
    read = _get(world.instance, short, detail="evidence", at=args[6]).evidence
    assert read is not None and read.value == long_value
    assert _get(world.instance, short, detail="evidence").evidence.value == "done"


@pytest.mark.parametrize(
    "value", ["x" * 300, "line\n" * 30, {"note": "x" * 200}, ["x" * 70, "y" * 70]]
)
def test_cli_width_cuts_offer_evidence_without_changing_other_surfaces(
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    value: object,
) -> None:
    from cruxible_client.contracts.claim_handles import short_claim_id

    monkeypatch.setattr(get_module, "_claim_value", lambda _row: value)
    monkeypatch.setattr(get_module, "_artifact_value", lambda _claim: value)
    instance = world["instance"]
    claim_id = world["claim"]
    short = short_claim_id(claim_id)
    for surface in ("cli", "mcp", "sdk"):
        subject = _get(instance, _SUBJECT, surface=surface).card
        history = _get(instance, claim_id, detail="history", surface=surface).history
        assert isinstance(subject, GetSubjectCard)
        assert history is not None
        if surface == "cli":
            assert f"cruxible get {short} --detail evidence" in subject.next
            assert (
                history.revisions[0]
                .next[0]
                .startswith(f"cruxible get {short} --detail evidence --at ")
            )
        else:
            assert not any("evidence" in step for step in subject.next)
            assert history.revisions[0].next == ()


# -- a Subject's history: its field events, what changed and why ---------------------


def _written(instance: PlaybillInstance, *changes: dict[str, Any], because: str) -> Any:
    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from tests.core_support._write_support import caller

    request = WriteRequest.model_validate({"because": because, "changes": list(changes)})
    outcome = service_playbill_write(instance, request=request, caller=caller())
    assert outcome.status == "accepted", outcome
    return outcome


@pytest.fixture
def fields_world(tmp_path: Path) -> dict[str, Any]:
    """One work item whose fields are stated, changed, reobserved, added to, retired, contested."""

    from tests.core_support._write_support import KIND, seed_write_surface

    instance, _ = seed_write_surface(tmp_path)
    item = f"{KIND}/wi-1"

    def put(field: str, value: object, **extra: object) -> dict[str, Any]:
        return {"op": "set", "subject": item, "field": field, "value": value, **extra}

    coordinates = {}
    first = _written(instance, put("status", "ready"), put("title", "Tidy"), because="First pass.")
    coordinates["first"] = first.coordinate.git_oid
    changed = _written(instance, put("status", "done"), because="Shipped.")
    coordinates["changed"] = changed.coordinate.git_oid
    reobserved = _written(
        instance,
        put("title", "Tidy", evidence={"kind": "self", "self": "Seen again."}),
        because="Looked again.",
    )
    coordinates["reobserved"] = reobserved.coordinate.git_oid
    _written(
        instance,
        {"op": "add", "subject": item, "field": "governs", "value": f"{KIND}/wi-2"},
        {"op": "add", "subject": item, "field": "governs", "value": f"{KIND}/wi-3"},
        because="Links.",
    )
    _written(
        instance,
        {
            "op": "retire",
            "target": {"subject": item, "field": "status"},
            "reason": "was-wrong",
            "because": "It never shipped.",
        },
        because="Correcting.",
    )
    _written(instance, put("title", "Contested", contend=True), because="Disagree.")
    return {
        "instance": instance,
        "item": item,
        "status": first.changes[0].claim,
        "title": first.changes[1].claim,
        "coordinates": coordinates,
    }


def _events(result: GetResult) -> Any:
    from cruxible_client.contracts.get_reads import GetSubjectHistory

    assert isinstance(result.history, GetSubjectHistory), result.history
    return result.history.events


def test_a_subject_history_lists_each_field_event_with_what_changed_and_why(
    fields_world: dict[str, Any],
) -> None:
    from cruxible_client.contracts.get_reads import GetChangeSetReason, GetSubjectHistory

    instance, item = fields_world["instance"], fields_world["item"]
    result = _get(instance, item, detail="history")
    assert isinstance(result.history, GetSubjectHistory)
    assert result.history.revisions and all(
        revision.change is None for revision in result.history.revisions
    )
    events = [event for event in _events(result) if event.field != "slug"]
    sequences = [event.sequence for event in events]
    assert sequences == sorted(sequences, reverse=True)
    timeline = [(event.field, event.change) for event in events]
    assert timeline[:2] == [("title", "stated"), ("status", "retired")]
    assert sorted(timeline[2:4]) == [("governs", "stated"), ("governs", "stated")]
    assert timeline[4:6] == [("title", "reobserved"), ("status", "changed")]
    assert sorted(timeline[6:]) == [("status", "stated"), ("title", "stated")]

    contested, retired = events[0], events[1]
    assert contested.contended is True and contested.value == "Contested"
    assert retired.retirement == "was-wrong" and retired.claim == fields_world["status"]
    assert isinstance(retired.reason, GetChangeSetReason)
    assert "It never shipped." in retired.reason.text
    changed = events[5]
    assert (changed.before, changed.value) == ("ready", "done")
    assert changed.reason == GetChangeSetReason(text="Shipped.", proposal=changed.reason.proposal)
    reobserved = events[4]
    assert reobserved.value == "Tidy" and reobserved.reason.text == "Looked again."
    stated = [event for event in events[6:] if event.field == "status"][0]
    assert stated.contended is False and stated.reason.text == "First pass."
    assert all(event.actor == "owner" and event.proposed_at for event in events)


def test_a_subject_history_narrows_to_one_field_and_stops_at_the_read_coordinate(
    fields_world: dict[str, Any],
) -> None:
    instance, item = fields_world["instance"], fields_world["item"]

    narrowed = _get(instance, item, detail="history", field="status")
    status = _events(narrowed)
    assert [event.change for event in status] == ["retired", "changed", "stated"]
    # One field's history: the Subject's own shell revisions are not that field's.
    assert narrowed.history.revisions == ()  # type: ignore[union-attr]
    assert (
        _events(_get(instance, item, detail="history", field="project.work_item.status")) == status
    )
    refused = _refusal(instance, item, detail="history", field="statuss")
    assert refused.error_code == "cruxible.get.unknown_field"
    assert "status" in refused.candidates
    claim_field = _refusal(instance, fields_world["status"], detail="history", field="status")
    assert claim_field.error_code == "cruxible.get.field_unsupported"

    earlier = _events(
        _get(instance, item, detail="history", at=fields_world["coordinates"]["changed"])
    )
    assert {(event.field, event.change) for event in earlier} - {("slug", "stated")} == {
        ("status", "changed"),
        ("status", "stated"),
        ("title", "stated"),
    }


def test_a_subject_history_pages_by_a_cursor_pinned_to_its_coordinate(
    fields_world: dict[str, Any],
) -> None:
    instance, item = fields_world["instance"], fields_world["item"]
    whole = _events(_get(instance, item, detail="history"))
    pages: list[Any] = []
    cursor: str | None = None
    while True:
        page = _get(instance, item, detail="history", limit=2, cursor=cursor)
        pages.extend(_events(page))
        if not page.truncated:
            break
        cursor = page.next_cursor
        assert cursor is not None
        first_cursor = cursor
    assert pages == list(whole)
    # The cursor continues only its own coordinate, and only its own field.
    with pytest.raises(ListCursorMismatch):
        _get(
            instance,
            item,
            detail="history",
            cursor=first_cursor,
            at=fields_world["coordinates"]["first"],
        )
    with pytest.raises(ListCursorMismatch):
        _get(instance, item, detail="history", cursor=first_cursor, field="status")


def test_a_claim_history_says_what_each_revision_did_and_why(
    fields_world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_client.contracts.get_reads import GetHistory

    instance = fields_world["instance"]
    history = _get(instance, fields_world["status"], detail="history").history
    assert isinstance(history, GetHistory)
    assert [item.change for item in history.revisions] == ["retired", "changed", "stated"]
    assert history.revisions[0].retirement == "was-wrong"
    assert [item.reason.text for item in history.revisions[1:]] == ["Shipped.", "First pass."]
    # --detail evidence keeps its rationale, through the same resolver.
    evidence = _get(instance, fields_world["title"], detail="evidence").evidence
    assert evidence is not None and evidence.rationale == "Looked again."
    # A pre-succession generation with no admission has no invented reason.
    monkeypatch.setattr(instance, "accepting_admission", lambda _oid: None)
    index = type(instance.proposal_evidence().index)
    monkeypatch.setattr(index, "rows", lambda *_args, **_kwargs: [])
    bare = _get(instance, fields_world["status"], detail="history").history
    assert bare is not None and all(item.reason is None for item in bare.revisions)


def test_subject_history_attachment_events_narrow_pin_coordinate_and_paginate(
    fields_world: dict[str, Any],
) -> None:
    """Subject history folds ClaimEvidenceAttachment events with field/at/cursor parity."""
    from cruxible_core.service.evidence.attachments import active_claim_evidence_attachments

    instance, item = fields_world["instance"], fields_world["item"]
    head = instance.accepted_coordinate()
    full_title_id = _get(instance, fields_world["title"], full_ids=True).ref
    assert active_claim_evidence_attachments(instance, head, full_title_id)

    # (a) Full history includes the attachment re-observation with its value and reason.
    whole = _events(_get(instance, item, detail="history"))
    reobs_events = [e for e in whole if e.field == "title" and e.change == "reobserved"]
    assert len(reobs_events) == 1
    assert reobs_events[0].value == "Tidy"
    assert reobs_events[0].reason is not None and reobs_events[0].reason.text == "Looked again."
    assert reobs_events[0].actor == "owner" and reobs_events[0].proposed_at

    # (b) field= narrowing keeps the title attachment event and excludes unrelated fields.
    title_only = _events(_get(instance, item, detail="history", field="title"))
    assert [e.change for e in title_only] == ["stated", "reobserved", "stated"]
    assert [e.value for e in title_only] == ["Contested", "Tidy", "Tidy"]
    assert title_only[1].reason is not None and title_only[1].reason.text == "Looked again."

    # (c) at= pinned coordinate BEFORE vs AFTER attachment never leaks future events.
    before_att = _events(
        _get(instance, item, detail="history", at=fields_world["coordinates"]["changed"])
    )
    assert all(not (e.field == "title" and e.change == "reobserved") for e in before_att)
    after_att = _events(
        _get(instance, item, detail="history", at=fields_world["coordinates"]["reobserved"])
    )
    after_pairs = [(e.field, e.change) for e in after_att if e.field != "slug"]
    assert after_pairs[:2] == [("title", "reobserved"), ("status", "changed")]
    assert sorted(after_pairs[2:]) == [("status", "stated"), ("title", "stated")]

    # (d) Multi-page cursor pagination (limit=2) matches unpaged history identically.
    for field_arg in (None, "title"):
        expected = whole if field_arg is None else title_only
        paged: list[Any] = []
        cursor: str | None = None
        first_cursor: str | None = None
        while True:
            page = _get(instance, item, detail="history", field=field_arg, limit=2, cursor=cursor)
            paged.extend(_events(page))
            if not page.truncated:
                break
            cursor = page.next_cursor
            assert cursor is not None
            if first_cursor is None:
                first_cursor = cursor
        assert paged == list(expected)
        assert first_cursor is not None
        with pytest.raises(ListCursorMismatch):
            _get(
                instance,
                item,
                detail="history",
                field=field_arg,
                cursor=first_cursor,
                at=fields_world["coordinates"]["changed"],
            )


def test_claim_evidence_rationale_reflects_active_attachment_and_respects_pinned_coordinate(
    fields_world: dict[str, Any],
) -> None:
    """Claim detail=evidence rationale uses latest active attachment <= coordinate."""
    instance = fields_world["instance"]
    title_claim = fields_world["title"]

    at_head = _get(instance, title_claim, detail="evidence").evidence
    assert at_head is not None and at_head.rationale == "Looked again."

    at_reobs = _get(
        instance,
        title_claim,
        detail="evidence",
        at=fields_world["coordinates"]["reobserved"],
    ).evidence
    assert at_reobs is not None and at_reobs.rationale == "Looked again."

    at_first = _get(
        instance,
        title_claim,
        detail="evidence",
        at=fields_world["coordinates"]["first"],
    ).evidence
    assert at_first is not None and at_first.rationale == "First pass."

    at_changed = _get(
        instance,
        title_claim,
        detail="evidence",
        at=fields_world["coordinates"]["changed"],
    ).evidence
    assert at_changed is not None and at_changed.rationale == "First pass."


def test_claim_evidence_rationale_ignores_unchanged_claim_evaluation_after_attachment(
    tmp_path: Path,
) -> None:
    """``_claim_rationale`` uses ``last_changed`` for both Claim and active attachments."""
    from dataclasses import replace

    from cruxible_client.contracts.claims import claim_path
    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.discovery.change_reasons import ChangeReasons
    from cruxible_core.service.discovery.get import _claim_rationale
    from cruxible_core.service.evidence.attachments import active_claim_evidence_attachments
    from tests.core_support._write_support import KIND, caller, seed_write_surface
    from tests.test_claims.test_claim_evidence_attachments import WI1, _stage_snapshot

    instance, _ = seed_write_surface(tmp_path)
    src_a, ev_a = _stage_snapshot(instance, source_id="snap.rat1", payload=b"evidence A\n")
    src_b, ev_b = _stage_snapshot(instance, source_id="snap.rat2", payload=b"evidence B\n")

    w1 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "First pass.",
                "sources": [src_a],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev_a,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w1.status == "accepted", w1
    claim_id = w1.changes[0].claim
    assert claim_id is not None
    coord_s1 = instance.accepted_coordinate()

    w2 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Looked again.",
                "sources": [src_b],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev_b,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w2.status == "accepted", w2
    coord_s2 = instance.accepted_coordinate()
    atts = active_claim_evidence_attachments(instance, coord_s2, f"Claim:{claim_id}")
    assert len(atts) == 1
    att_path = atts[0][0]

    w3 = _written(
        instance,
        {"op": "set", "subject": f"{KIND}/wi-2", "field": "status", "value": "done"},
        because="Unrelated evaluation rationale.",
    )
    assert w3.status == "accepted", w3
    coord_s3 = instance.accepted_coordinate()

    c_path = claim_path(claim_id)
    with instance.accepted_history_reader() as h:
        seq_1 = h.last_changed((c_path,))[c_path]
        seq_2 = h.last_changed((att_path,))[att_path]
        seq_3 = h.sequence
        assert seq_1 < seq_2 < seq_3

    # Add an unchanged Claim evaluation member onto seq_3's retained ChangeSet
    # record (no Git tree byte change on c_path, matching test_history_index.py)
    # and resync the history index so accepted_member_locations holds seq_3 while
    # artifact_versions stays at seq_1 (Claim) and seq_2 (attachment).
    recovered = instance._recovered
    assert recovered is not None
    gen_1 = recovered.history[seq_1]
    gen_3 = recovered.history[seq_3]
    assert gen_1.record is not None and gen_3.record is not None
    claim_member = next(m for m in gen_1.record.members if m.path == c_path)
    updated_record_3 = gen_3.record.model_copy(
        update={"members": (*gen_3.record.members, claim_member)}
    )
    updated_gen_3 = replace(gen_3, retained_record=updated_record_3, record_digest=None)
    new_history = (*recovered.history[:seq_3], updated_gen_3)
    instance._recovered = replace(recovered, history=new_history, head=updated_gen_3)
    instance._accepted_history_index.invalidate()
    if instance._accepted_history_index.path.exists():
        instance._accepted_history_index.path.unlink()

    with instance.accepted_history_reader() as h:
        latest = h.latest_member(c_path)
        assert latest is not None and latest.sequence == seq_3
        assert ChangeReasons(instance).rationale(h.generation(seq_3), c_path) == (
            "Unrelated evaluation rationale."
        )
        assert h.last_changed((c_path, att_path)) == {c_path: seq_1, att_path: seq_2}

    assert _claim_rationale(instance, coord_s3, claim_id) == "Looked again."
    assert (
        _claim_rationale(instance, coord_s3, claim_id, active_attachment_paths=(att_path,))
        == "Looked again."
    )
    assert _claim_rationale(instance, coord_s1, claim_id) == "First pass."
    assert _claim_rationale(instance, coord_s1, claim_id, active_attachment_paths=()) == (
        "First pass."
    )


def test_subject_history_attachment_retire_after_inline_fold_does_not_report_replaced(
    tmp_path: Path,
) -> None:
    """Retiring a redundant attachment folded inline must not falsely report replaced captures."""
    from cruxible_client.contracts.artifacts import ArtifactLifecycle
    from cruxible_client.contracts.claim_evidence_attachments import (
        claim_evidence_digest,
        render_claim_evidence,
    )
    from cruxible_client.contracts.claims import (
        claim_artifact_digest,
        claim_path,
        parse_claim,
        render_claim,
    )
    from cruxible_client.contracts.get_reads import (
        GetFieldRebound,
        GetFieldReobserved,
        GetFieldStated,
        GetSubjectHistory,
    )
    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.proposals.proposals import ProposalAdmissionRequest
    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.evidence.attachments import (
        active_claim_evidence_attachments,
        merge_claim_with_attachments,
    )
    from tests.core_support._write_support import OWNER, caller, seed_write_surface
    from tests.test_claims.test_claim_evidence_attachments import WI1, _stage_snapshot

    instance, _ = seed_write_surface(tmp_path)
    src_a, ev_a = _stage_snapshot(instance, source_id="snap.hist_a", payload=b"inline A\n")
    src_b, ev_b = _stage_snapshot(instance, source_id="snap.hist_b", payload=b"attached B\n")

    w1 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed Claim citing A.",
                "sources": [src_a],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev_a,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w1.status == "accepted", w1
    claim_id = w1.changes[0].claim
    assert claim_id is not None

    w2 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Attach B to Claim citing A.",
                "sources": [src_b],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev_b,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w2.status == "accepted", w2
    head_attached = instance.accepted_coordinate()
    c_path = claim_path(claim_id)
    claim_v1 = parse_claim(instance.blob_at(head_attached.git_oid, c_path) or b"", path=c_path)
    atts = active_claim_evidence_attachments(instance, head_attached, claim_v1.identity.qualified)
    assert len(atts) == 1
    att_path, live_att = atts[0]

    # Fold B inline while keeping the live attachment active.
    folded = merge_claim_with_attachments(claim_v1, (live_att,))
    claim_v2 = folded.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_artifact_digest(claim_v1).tagged,
            )
        }
    )
    tree_fold = dict(instance.tree_at(head_attached.git_oid))
    tree_fold[c_path] = render_claim(claim_v2)
    sub_fold = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/fold-b-inline-hist",
            proposed_base_oid=head_attached.git_oid,
            rationale="Fold B inline.",
        ),
        candidate_tree=tree_fold,
        timestamp="2026-12-03T12:06:00.000000Z",
    )
    assert sub_fold.candidate is not None, sub_fold.evaluation.diagnostics
    service_activate_playbill_proposal(
        instance, proposal_id=sub_fold.admission.proposal_id, activated_by=OWNER.actor_id
    )
    head_folded = instance.accepted_coordinate()

    # Retire ONLY B's attachment while B remains inline on the Claim.
    retired_att = live_att.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired",
                predecessor_digest=claim_evidence_digest(live_att).tagged,
            )
        }
    )
    tree_retire = dict(instance.tree_at(head_folded.git_oid))
    tree_retire[att_path] = render_claim_evidence(retired_att)
    sub_retire = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/retire-redundant-att",
            proposed_base_oid=head_folded.git_oid,
            rationale="Retire redundant attachment B.",
        ),
        candidate_tree=tree_retire,
        timestamp="2026-12-03T12:06:01.000000Z",
    )
    assert sub_retire.candidate is not None, sub_retire.evaluation.diagnostics
    service_activate_playbill_proposal(
        instance, proposal_id=sub_retire.admission.proposal_id, activated_by=OWNER.actor_id
    )

    hist = _get(instance, WI1, detail="history", field="status").history
    assert isinstance(hist, GetSubjectHistory)
    assert [e.change for e in hist.events] == ["reobserved", "reobserved", "reobserved", "stated"]
    assert isinstance(hist.events[0], GetFieldReobserved)
    assert not any(isinstance(e, GetFieldRebound) for e in hist.events)
    assert hist.events[0].reason is not None
    assert getattr(hist.events[0].reason, "text", None) == "Retire redundant attachment B."
    assert isinstance(hist.events[3], GetFieldStated)


def test_subject_history_attachment_real_retire_and_rebind_reports_effective_delta(
    tmp_path: Path,
) -> None:
    """Real attachment retirement and attachment swap report exact effective replaced/by."""
    from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle
    from cruxible_client.contracts.claim_evidence_attachments import (
        ClaimEvidenceAttachment,
        claim_evidence_digest,
        claim_evidence_id,
        claim_evidence_path,
        render_claim_evidence,
    )
    from cruxible_client.contracts.claims import (
        ClaimBacking,
        build_claim_citation,
        claim_artifact_digest,
        claim_path,
        claim_statement_digest,
        parse_claim,
    )
    from cruxible_client.contracts.get_reads import (
        GetFieldRebound,
        GetFieldReobserved,
        GetSubjectHistory,
    )
    from cruxible_client.contracts.write import WriteRequest, capture_handle
    from cruxible_core.proposals.proposals import ProposalAdmissionRequest
    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.evidence.attachments import active_claim_evidence_attachments
    from tests.core_support._write_support import KIND, OWNER, caller, seed_write_surface
    from tests.test_claims.test_claim_evidence_attachments import WI1, _stage_snapshot

    instance, _ = seed_write_surface(tmp_path)
    src_a1, ev_a1 = _stage_snapshot(instance, source_id="snap.rebind_a", payload=b"evidence A v1\n")
    src_a2, ev_a2 = _stage_snapshot(
        instance, source_id="snap.rebind_a", payload=b"evidence A v2\n", replace=True
    )
    src_b1, ev_b1 = _stage_snapshot(instance, source_id="snap.rebind_b", payload=b"evidence B v1\n")
    src_b2, ev_b2 = _stage_snapshot(
        instance, source_id="snap.rebind_b", payload=b"evidence B v2\n", replace=True
    )

    # Seed WI1 citing snap.rebind_a v1 inline.
    w1 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed A v1.",
                "sources": [src_a1],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev_a1,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w1.status == "accepted", w1
    claim_id = w1.changes[0].claim
    assert claim_id is not None

    # Attach snap.rebind_a v2 (same CaptureContract as surviving A v1), then genuinely
    # retire only that attachment -> effective backing drops A v2 (replaced=(A2,), by=()).
    w2 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Attach A v2.",
                "sources": [src_a2],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev_a2,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w2.status == "accepted", w2
    head2 = instance.accepted_coordinate()
    atts_a2 = active_claim_evidence_attachments(instance, head2, f"Claim:{claim_id}")
    assert len(atts_a2) == 1
    att_a2_path, att_a2 = atts_a2[0]
    cap_a2 = att_a2.backing.citations[0].capture_digest

    tree_drop_a2 = dict(instance.tree_at(head2.git_oid))
    tree_drop_a2[att_a2_path] = render_claim_evidence(
        att_a2.model_copy(
            update={
                "lifecycle": ArtifactLifecycle(
                    state="retired", predecessor_digest=claim_evidence_digest(att_a2).tagged
                )
            }
        )
    )
    sub_drop = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/drop-att-a2",
            proposed_base_oid=head2.git_oid,
            rationale="Drop attachment A v2.",
        ),
        candidate_tree=tree_drop_a2,
        timestamp="2026-12-03T12:07:00.000000Z",
    )
    assert sub_drop.candidate is not None, sub_drop.evaluation.diagnostics
    service_activate_playbill_proposal(
        instance, proposal_id=sub_drop.admission.proposal_id, activated_by=OWNER.actor_id
    )

    # Attach snap.rebind_b v1, register snap.rebind_b v2 on WI2 (matching CaptureContract),
    # then swap attachment B v1 -> B v2 in one attachment-only generation.
    w3 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Attach B v1.",
                "sources": [src_b1],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev_b1,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w3.status == "accepted", w3
    head3 = instance.accepted_coordinate()
    atts_b1 = active_claim_evidence_attachments(instance, head3, f"Claim:{claim_id}")
    assert len(atts_b1) == 1
    att_b1_path, att_b1 = atts_b1[0]
    cap_b1 = att_b1.backing.citations[0].capture_digest

    w_b2 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Observe B v2 on WI2.",
                "sources": [src_b2],
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-2",
                        "field": "status",
                        "value": "done",
                        "evidence": ev_b2,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w_b2.status == "accepted", w_b2
    other_claim_id = w_b2.changes[0].claim
    assert other_claim_id is not None
    head_b2 = instance.accepted_coordinate()
    other_claim = parse_claim(
        instance.blob_at(head_b2.git_oid, claim_path(other_claim_id)) or b"",
        path=claim_path(other_claim_id),
    )
    cap_b2 = other_claim.backing.capture_digests[0]
    b2_pins = tuple(
        pin
        for pin in other_claim.pins
        if pin.role in {"capture-contract", "provider", "procedure", "line"}
    )

    c_path = claim_path(claim_id)
    base_claim = parse_claim(instance.blob_at(head_b2.git_oid, c_path) or b"", path=c_path)
    base_art_digest = claim_artifact_digest(base_claim).tagged
    base_stmt_digest = claim_statement_digest(base_claim.statement).tagged
    cit_b2 = build_claim_citation(
        base_claim.identity, capture_digest=cap_b2, role="evidence", origin="independent"
    )
    ev_b2_id = claim_evidence_id(
        base_claim.identity,
        claim_artifact_digest=base_art_digest,
        claim_statement_digest=base_stmt_digest,
        citations=(cit_b2,),
    )
    att_b2 = ClaimEvidenceAttachment(
        identity=ArtifactIdentity(kind="ClaimEvidence", name=ev_b2_id),
        claim=base_claim.identity,
        claim_artifact_digest=base_art_digest,
        claim_statement_digest=base_stmt_digest,
        backing=ClaimBacking(
            referent_context=base_claim.backing.referent_context,
            capture_digests=(cap_b2,),
            citations=(cit_b2,),
        ),
        pins=b2_pins,
    )
    tree_swap = dict(instance.tree_at(head_b2.git_oid))
    tree_swap[att_b1_path] = render_claim_evidence(
        att_b1.model_copy(
            update={
                "lifecycle": ArtifactLifecycle(
                    state="retired", predecessor_digest=claim_evidence_digest(att_b1).tagged
                )
            }
        )
    )
    tree_swap[claim_evidence_path(ev_b2_id)] = render_claim_evidence(att_b2)
    sub_swap = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/swap-att-b1-for-b2",
            proposed_base_oid=head_b2.git_oid,
            rationale="Swap attachment B v1 for B v2.",
        ),
        candidate_tree=tree_swap,
        timestamp="2026-12-03T12:07:01.000000Z",
    )
    assert sub_swap.candidate is not None, sub_swap.evaluation.diagnostics
    service_activate_playbill_proposal(
        instance, proposal_id=sub_swap.admission.proposal_id, activated_by=OWNER.actor_id
    )

    hist = _get(instance, WI1, detail="history", field="status").history
    assert isinstance(hist, GetSubjectHistory)
    assert [e.change for e in hist.events] == [
        "rebound",
        "reobserved",
        "rebound",
        "reobserved",
        "stated",
    ]
    swap_ev = hist.events[0]
    assert isinstance(swap_ev, GetFieldRebound)
    assert swap_ev.replaced == (capture_handle(cap_b1),)
    assert swap_ev.by == (capture_handle(cap_b2),)
    assert swap_ev.reason is not None
    assert getattr(swap_ev.reason, "text", None) == "Swap attachment B v1 for B v2."
    assert isinstance(hist.events[1], GetFieldReobserved)
    drop_ev = hist.events[2]
    assert isinstance(drop_ev, GetFieldRebound)
    assert drop_ev.replaced == (capture_handle(cap_a2),)
    assert drop_ev.by == ()
    assert drop_ev.reason is not None
    assert getattr(drop_ev.reason, "text", None) == "Drop attachment A v2."


def test_subject_history_same_generation_claim_and_attachment_delta_is_coherent(
    tmp_path: Path,
) -> None:
    """Same-generation Claim revision and attachment retirement emit one coherent event."""
    from cruxible_client.contracts.artifacts import ArtifactLifecycle
    from cruxible_client.contracts.claim_evidence_attachments import (
        claim_evidence_digest,
        render_claim_evidence,
    )
    from cruxible_client.contracts.claims import (
        ClaimBacking,
        build_claim_citation,
        claim_artifact_digest,
        claim_path,
        merge_claim_citations,
        parse_claim,
        render_claim,
    )
    from cruxible_client.contracts.get_reads import GetFieldRebound, GetSubjectHistory
    from cruxible_client.contracts.write import WriteRequest, capture_handle
    from cruxible_core.proposals.proposals import ProposalAdmissionRequest
    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.evidence.attachments import (
        _merge_artifact_pins,
        active_claim_evidence_attachments,
    )
    from tests.core_support._write_support import KIND, OWNER, caller, seed_write_surface
    from tests.test_claims.test_claim_evidence_attachments import WI1, _stage_snapshot

    instance, _ = seed_write_surface(tmp_path)
    src_a, ev_a = _stage_snapshot(instance, source_id="snap.same_a", payload=b"same-gen A\n")
    src_b1, ev_b1 = _stage_snapshot(instance, source_id="snap.same_b", payload=b"same-gen B v1\n")
    src_b2, ev_b2 = _stage_snapshot(
        instance, source_id="snap.same_b", payload=b"same-gen B v2\n", replace=True
    )

    w1 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed A.",
                "sources": [src_a],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev_a,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w1.status == "accepted", w1
    claim_id = w1.changes[0].claim
    assert claim_id is not None

    w2 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Attach B v1.",
                "sources": [src_b1],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev_b1,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w2.status == "accepted", w2

    w_b2 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Observe B v2 on WI2.",
                "sources": [src_b2],
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-2",
                        "field": "status",
                        "value": "done",
                        "evidence": ev_b2,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w_b2.status == "accepted", w_b2
    other_claim_id = w_b2.changes[0].claim
    assert other_claim_id is not None

    head2 = instance.accepted_coordinate()
    other_claim = parse_claim(
        instance.blob_at(head2.git_oid, claim_path(other_claim_id)) or b"",
        path=claim_path(other_claim_id),
    )
    cap_b2 = other_claim.backing.capture_digests[0]
    b2_pins = tuple(
        pin
        for pin in other_claim.pins
        if pin.role in {"capture-contract", "provider", "procedure", "line"}
    )

    c_path = claim_path(claim_id)
    claim_v1 = parse_claim(instance.blob_at(head2.git_oid, c_path) or b"", path=c_path)
    atts_b1 = active_claim_evidence_attachments(instance, head2, claim_v1.identity.qualified)
    assert len(atts_b1) == 1
    att_b1_path, att_b1 = atts_b1[0]
    cap_b1 = att_b1.backing.citations[0].capture_digest

    # In ONE generation: keep A inline and add B v2 inline (inline-only sees {A} -> {A, B2}
    # and would falsely look like reobserved) while retiring attachment B v1 (effective
    # backing drops B v1 and adds B v2 -> must emit one GetFieldRebound(replaced=(B1,), by=(B2,))).
    cit_b2 = build_claim_citation(
        claim_v1.identity, capture_digest=cap_b2, role="evidence", origin="independent"
    )
    claim_v2 = claim_v1.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_artifact_digest(claim_v1).tagged,
            ),
            "backing": ClaimBacking(
                procedure_evidence=claim_v1.backing.procedure_evidence,
                referent_context=claim_v1.backing.referent_context,
                capture_digests=tuple(
                    sorted(
                        {*claim_v1.backing.capture_digests, cap_b2},
                        key=lambda item: item.encode("ascii"),
                    )
                ),
                citations=merge_claim_citations(claim_v1.backing.citations, (cit_b2,)),
                attestation_digests=claim_v1.backing.attestation_digests,
                input_claim_digests=claim_v1.backing.input_claim_digests,
                reducer_digest=claim_v1.backing.reducer_digest,
                source_mappings=claim_v1.backing.source_mappings,
            ),
            "pins": _merge_artifact_pins((claim_v1.pins, b2_pins)),
        }
    )
    retired_att_b1 = att_b1.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired",
                predecessor_digest=claim_evidence_digest(att_b1).tagged,
            )
        }
    )
    tree_combined = dict(instance.tree_at(head2.git_oid))
    tree_combined[c_path] = render_claim(claim_v2)
    tree_combined[att_b1_path] = render_claim_evidence(retired_att_b1)
    sub_combined = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/same-gen-claim-and-att",
            proposed_base_oid=head2.git_oid,
            rationale="Add B v2 inline and retire attachment B v1 together.",
        ),
        candidate_tree=tree_combined,
        timestamp="2026-12-03T12:08:00.000000Z",
    )
    assert sub_combined.candidate is not None, sub_combined.evaluation.diagnostics
    service_activate_playbill_proposal(
        instance, proposal_id=sub_combined.admission.proposal_id, activated_by=OWNER.actor_id
    )

    hist = _get(instance, WI1, detail="history", field="status").history
    assert isinstance(hist, GetSubjectHistory)
    assert [e.change for e in hist.events] == ["rebound", "reobserved", "stated"]
    combined_ev = hist.events[0]
    assert isinstance(combined_ev, GetFieldRebound)
    assert combined_ev.replaced == (capture_handle(cap_b1),)
    assert combined_ev.by == (capture_handle(cap_b2),)
    assert combined_ev.reason is not None
    assert (
        getattr(combined_ev.reason, "text", None)
        == "Add B v2 inline and retire attachment B v1 together."
    )


def test_a_built_in_name_as_printed_is_gettable_and_next_prints_it(
    world: dict[str, Any],
) -> None:
    """Walkthrough S8: the card prints one spelling, and that spelling resolves."""

    instance = world["instance"]
    shown = public_name(_CONTRACT_NAME)
    assert shown != _CONTRACT_NAME and shown.startswith("CaptureContract:cruxible.")
    # The public spelling reads the stored artifact; typed JSON keeps the stored name.
    assert _get(instance, shown).ref == _get(instance, _CONTRACT_NAME).ref == _CONTRACT_NAME
    card = _get(instance, f"ClaimType:{PREDICATE}", surface="cli").card
    assert card is not None
    steps = " ".join(card.next)
    assert f"cruxible get {shown}" in steps and "playbill." not in steps


def test_a_literal_cruxible_name_is_read_as_written_not_as_a_built_in(tmp_path: Path) -> None:
    """Review: the printed spelling of a built-in is a fallback, never a shadow."""

    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.captures import capture_contract_path, render_capture_contract
    from tests.test_claims.test_identity_evidence_rules import (
        IDENTITY,
        ORIGINAL,
        _v6_type,
        _World,
    )

    world = _World(tmp_path)
    world.seed(_v6_type())
    public = public_name(IDENTITY.qualified)
    literal_name = public.partition(":")[2]
    assert literal_name.startswith("cruxible.foreign-source.")
    # An adopter's CaptureContract literally named with the public spelling.
    literal = ORIGINAL.model_copy(
        update={"identity": ArtifactIdentity(kind="CaptureContract", name=literal_name)}
    )
    tree = world.tree()
    tree[capture_contract_path(literal_name)] = render_capture_contract(literal)
    world.accept(tree, name="literal-contract")
    instance = world.instance

    assert _get(instance, public).ref == public
    assert _get(instance, IDENTITY.qualified).ref == IDENTITY.qualified
    # A Contract (not a CaptureContract) of that spelling is not a built-in name.
    assert stored_name(f"Contract:{literal_name}") == f"Contract:{literal_name}"


def test_a_kind_id_ending_in_json_reads_as_its_subject_and_a_long_list_names_one_read(
    tmp_path: Path,
) -> None:
    """An SBOM file name as a key: the card's own ``kind/id`` is gettable as printed.

    A field listing many Claims, cut for a CLI card's width, names its whole list
    once (``--json``) instead of one evidence read per Claim.
    """

    from tests.core_support._write_support import KIND, seed_write_surface

    instance, _ = seed_write_surface(tmp_path)
    inventory = f"{KIND}/sbom.cdx.json"
    targets = [f"{KIND}/component-with-a-long-name-{index}" for index in range(8)]
    _written(
        instance,
        {"op": "set", "subject": inventory, "field": "status", "value": "ready"},
        *({"op": "set", "subject": item, "field": "status", "value": "ready"} for item in targets),
        because="Inventory and components.",
    )
    _written(
        instance,
        *({"op": "add", "subject": inventory, "field": "governs", "value": t} for t in targets),
        because="It governs every component.",
    )

    for ref in (inventory, f"Subject:{inventory}"):
        card = _get(instance, ref, surface="cli").card
        assert isinstance(card, GetSubjectCard) and card.subject == inventory
    history = _get(instance, inventory, detail="history")
    assert history.ref == inventory and history.history is not None
    # An accepted path still reads as that artifact; a missing id of a known kind
    # refuses as a Subject, with the nearest names.
    missing = _refusal(instance, f"{KIND}/nothing.json")
    assert "no accepted Subject" in str(missing)

    card = _get(instance, inventory, surface="cli").card
    assert isinstance(card, GetSubjectCard)
    assert f"cruxible get {inventory} --json" in card.next
    assert not any("--detail evidence" in step for step in card.next)


def test_subject_field_ref_across_details_and_refusals(tmp_path: Path) -> None:
    """``kind/id#field`` works across summary, why, evidence, proof, history, and dependents."""

    from cruxible_client.contracts.backlinks import BacklinksRequest
    from cruxible_client.contracts.get_reads import GetSubjectHistory
    from cruxible_core.service.discovery.backlinks import service_playbill_backlinks
    from tests.core_support._write_support import KIND, seed_write_surface

    instance, _ = seed_write_surface(tmp_path)
    p1 = f"{KIND}/p1"
    dep_status_sub = f"{KIND}/dep-status"
    dep_title_sub = f"{KIND}/dep-title"
    g1 = f"{KIND}/g1"
    g2 = f"{KIND}/g2"

    first = _written(
        instance,
        {"op": "set", "subject": p1, "field": "status", "value": "blocked"},
        {"op": "set", "subject": p1, "field": "title", "value": "Initial title"},
        {"op": "set", "subject": g1, "field": "status", "value": "ready"},
        {"op": "set", "subject": g2, "field": "status", "value": "ready"},
        because="Seed premise and targets.",
    )
    assert first.coordinate is not None
    coord_after_seed = first.coordinate.git_oid

    second = _written(
        instance,
        {"op": "set", "subject": p1, "field": "status", "value": "ready"},
        {
            "op": "set",
            "subject": dep_status_sub,
            "field": "status",
            "value": "ready",
            "based_on": [f"{p1}#status"],
        },
        {
            "op": "set",
            "subject": dep_title_sub,
            "field": "status",
            "value": "ready",
            "based_on": [f"{p1}#title"],
        },
        {"op": "add", "subject": p1, "field": "governs", "value": g1},
        {"op": "add", "subject": p1, "field": "governs", "value": g2},
        because="Revise status, wire field-specific dependents, and add governs.",
    )
    status_dep_claim = next(
        c.claim for c in second.changes if c.subject == dep_status_sub and c.claim
    )
    title_dep_claim = next(
        c.claim for c in second.changes if c.subject == dep_title_sub and c.claim
    )
    status_claim = next(c.claim for c in second.changes if c.subject == p1 and c.field == "status")
    assert status_dep_claim and title_dep_claim and status_claim

    # Summary: short field, full predicate, @kind/id#field, and Subject:kind/id#field all work.
    for variant in (
        f"{p1}#status",
        f"{p1}#{KIND}.status",
        f"@{p1}#status",
        f"Subject:{p1}#status",
    ):
        summary = _get(instance, variant)
        assert summary.kind == "subject"
        assert summary.ref == f"{p1}#status"
        assert isinstance(summary.card, GetSubjectCard)
        assert len(summary.card.claims) == 1
        assert summary.card.claims[0].predicate == "status"
        assert summary.card.claims[0].value == "ready"
        assert summary.card.claims[0].claim == status_claim

    # Summary on an unset field (0 live Claims) succeeds with empty claims list.
    empty_summary = _get(instance, f"{dep_status_sub}#title")
    assert empty_summary.kind == "subject"
    assert empty_summary.ref == f"{dep_status_sub}#title"
    assert isinstance(empty_summary.card, GetSubjectCard)
    assert empty_summary.card.claims == ()

    # Summary on a multi-value field returns all live values for that field.
    multi_summary = _get(instance, f"{p1}#governs")
    assert isinstance(multi_summary.card, GetSubjectCard)
    assert len(multi_summary.card.claims) == 1
    assert set(multi_summary.card.claims[0].value) == {g1, g2}  # type: ignore[arg-type]

    # Dependents: strictly isolated per field, plus empty field and historical --at.
    status_deps = _get(instance, f"{p1}#status", detail="dependents")
    assert status_deps.kind == "subject" and status_deps.ref == f"{p1}#status"
    assert status_deps.dependents is not None
    assert [d.claim for d in status_deps.dependents.dependents] == [status_dep_claim]

    title_deps = _get(instance, f"{p1}#title", detail="dependents")
    assert title_deps.dependents is not None
    assert [d.claim for d in title_deps.dependents.dependents] == [title_dep_claim]

    empty_deps = _get(instance, f"{dep_status_sub}#title", detail="dependents")
    assert empty_deps.dependents is not None
    assert empty_deps.dependents.dependents == ()

    hist_deps = _get(instance, f"{p1}#status", detail="dependents", at=coord_after_seed)
    assert hist_deps.dependents is not None
    assert hist_deps.dependents.dependents == ()

    # History: narrowed to the named field with no shell revisions.
    hist = _get(instance, f"{p1}#status", detail="history")
    assert hist.kind == "subject" and hist.ref == f"{p1}#status"
    assert isinstance(hist.history, GetSubjectHistory)
    assert hist.history.revisions == ()
    assert [e.field for e in hist.history.events] == ["status", "status"]
    assert [e.value for e in hist.history.events] == ["ready", "blocked"]

    # Matching explicit field= is accepted; conflicting field= refuses.
    same_field_hist = _get(instance, f"{p1}#status", detail="history", field="status")
    assert isinstance(same_field_hist.history, GetSubjectHistory)
    assert len(same_field_hist.history.events) == 2
    conflict = _refusal(instance, f"{p1}#status", detail="history", field="title")
    assert conflict.error_code == "cruxible.get.field_unsupported"

    # Why / evidence / proof: delegate to the slot's single live Claim.
    why = _get(instance, f"{p1}#status", detail="why")
    assert why.kind == "claim" and why.ref == f"{p1}#status" and why.why is not None
    assert why.why["claim"]["envelope"]["identity"] == f"Claim:{status_claim}"

    ev = _get(instance, f"{p1}#status", detail="evidence")
    assert ev.kind == "claim" and ev.ref == f"{p1}#status" and ev.evidence is not None
    assert ev.evidence.value == "ready"

    proof = _get(instance, f"{p1}#status", detail="proof")
    assert proof.kind == "claim" and proof.ref == f"{p1}#status" and proof.proof is not None
    # Proof preserves the full canonical 32-hex Claim identity.
    proof_identity = proof.proof["envelope"]["identity"]
    assert (
        proof_identity.startswith(f"Claim:{status_claim}")
        and len(proof_identity) == len("Claim:CLM-") + 32
    )

    # Why / evidence / proof on 0 live Claims -> ref_not_found naming history.
    for detail_name in ("why", "evidence", "proof"):
        empty_refusal = _refusal(instance, f"{dep_status_sub}#title", detail=detail_name)
        assert empty_refusal.error_code == "cruxible.get.ref_not_found"
        assert "history" in (empty_refusal.repair_line or "")

    # Why / evidence / proof on 2+ live Claims -> ref_ambiguous naming the CLM- candidates.
    for detail_name in ("why", "evidence", "proof"):
        ambig = _refusal(instance, f"{p1}#governs", detail=detail_name)
        assert ambig.error_code == "cruxible.get.ref_ambiguous"
        assert len(ambig.candidates) == 2
        assert all(c.startswith("CLM-") for c in ambig.candidates)

    # Unsupported details on kind/id#field refuse with cruxible.get.detail_unsupported.
    for bad_detail in ("incoming", "pairs", "backlinks", "notes", "body", "runs"):
        bad = _refusal(instance, f"{p1}#status", detail=bad_detail)
        assert bad.error_code == "cruxible.get.detail_unsupported"
        assert set(bad.context["allowed"]) == {
            "summary",
            "evidence",
            "why",
            "history",
            "dependents",
            "proof",
        }

    with pytest.raises(ReadRefusalError) as backlinks_err:
        service_playbill_backlinks(
            instance,
            request=BacklinksRequest(ref=f"{p1}#status"),
            access=_ACCESS,
        )
    assert backlinks_err.value.error_code == "cruxible.backlinks.target_unsupported"

    # Unknown field refuses with cruxible.get.unknown_field and nearest candidates.
    unknown = _refusal(instance, f"{p1}#statuz")
    assert unknown.error_code == "cruxible.get.unknown_field"
    assert "status" in unknown.candidates

    # Invalid #field syntax refuses with cruxible.get.ref_malformed.
    for malformed in (
        f"{p1}#",
        "#status",
        f"{p1}#a#b",
        f"{p1}#Status",
        f"{p1}#a..b",
        "CLM-01234567#status",
        "Document:design#heading",
        "bare#status",
    ):
        refused = _refusal(instance, malformed)
        assert refused.error_code == "cruxible.get.ref_malformed", malformed


def test_subject_history_page_ignores_retired_attachments_at_two_scales(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Subject detail='history' excludes retired attachments via live intervals before blobs_at.

    Across 0 vs 6 vs 18 prior attach-and-retire cycles on one Claim with constant live backing
    and limit=1, requested blob paths and parse_claim_evidence calls must stay constant.
    """
    from cruxible_client.contracts import claim_evidence_attachments as cea_mod
    from cruxible_client.contracts.artifacts import ArtifactLifecycle
    from cruxible_client.contracts.claim_evidence_attachments import (
        claim_evidence_digest,
        render_claim_evidence,
    )
    from cruxible_client.contracts.get_reads import GetFieldReobserved
    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.proposals.proposals import ProposalAdmissionRequest
    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.evidence.attachments import active_claim_evidence_attachments
    from tests.core_support._write_support import OWNER, caller, seed_write_surface
    from tests.test_claims.test_claim_evidence_attachments import WI1, _stage_snapshot

    metrics: dict[int, tuple[int, int, str]] = {}
    for retired_cycles in (0, 6, 18):
        case_dir = tmp_path / f"cycles-{retired_cycles}"
        case_dir.mkdir(parents=True)
        instance, _owner = seed_write_surface(case_dir)
        src_a, ev_a = _stage_snapshot(
            instance, source_id="snap.hist_scale_a", payload=b"inline-A\n"
        )
        w0 = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {
                    "because": "State Claim with inline A.",
                    "sources": [src_a],
                    "changes": [
                        {
                            "op": "set",
                            "subject": WI1,
                            "field": "status",
                            "value": "ready",
                            "evidence": ev_a,
                        }
                    ],
                    "full_ids": True,
                }
            ),
            caller=caller(),
        )
        assert w0.status == "accepted", w0
        claim_id = w0.changes[0].claim
        assert claim_id is not None

        for step in range(retired_cycles):
            src_c, ev_c = _stage_snapshot(
                instance,
                source_id="snap.hist_scale_a",
                payload=f"churn-{step}\n".encode(),
                replace=True,
            )
            w_att = service_playbill_write(
                instance,
                request=WriteRequest.model_validate(
                    {
                        "because": f"Attach transient evidence {step}.",
                        "sources": [src_c],
                        "changes": [
                            {
                                "op": "set",
                                "subject": WI1,
                                "field": "status",
                                "value": "ready",
                                "evidence": ev_c,
                            }
                        ],
                        "full_ids": True,
                    }
                ),
                caller=caller(),
            )
            assert w_att.status == "accepted", w_att
            head_c = instance.accepted_coordinate()
            live_atts = active_claim_evidence_attachments(instance, head_c, f"Claim:{claim_id}")
            assert len(live_atts) == 1
            att_p, att_obj = live_atts[0]
            tree_ret = dict(instance.tree_at(head_c.git_oid))
            tree_ret[att_p] = render_claim_evidence(
                att_obj.model_copy(
                    update={
                        "lifecycle": ArtifactLifecycle(
                            state="retired",
                            predecessor_digest=claim_evidence_digest(att_obj).tagged,
                        )
                    }
                )
            )
            sub_ret = instance.proposal_service().submit(
                actor=OWNER,
                request=ProposalAdmissionRequest(
                    target_ref=f"refs/proposals/owner/retire-churn-{retired_cycles}-{step}",
                    proposed_base_oid=head_c.git_oid,
                    rationale=f"Retire transient evidence {step}.",
                ),
                candidate_tree=tree_ret,
                timestamp=f"2026-12-03T12:{step // 60:02d}:{step % 60:02d}.000000Z",
            )
            assert sub_ret.candidate is not None, sub_ret.evaluation.diagnostics
            service_activate_playbill_proposal(
                instance,
                proposal_id=sub_ret.admission.proposal_id,
                activated_by=OWNER.actor_id,
            )

        # Final live attachment B under snap.hist_scale_b.
        src_b, ev_b = _stage_snapshot(instance, source_id="snap.hist_scale_b", payload=b"live-B\n")
        w_b = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {
                    "because": "Attach final live B.",
                    "sources": [src_b],
                    "changes": [
                        {
                            "op": "set",
                            "subject": WI1,
                            "field": "status",
                            "value": "ready",
                            "evidence": ev_b,
                        }
                    ],
                    "full_ids": True,
                }
            ),
            caller=caller(),
        )
        assert w_b.status == "accepted", w_b

        requested_paths = 0
        parse_calls = 0
        orig_blobs_at = instance.blobs_at
        orig_parse = cea_mod.parse_claim_evidence

        def _counting_blobs_at(git_oid: str, paths: Any, _orig: Any = orig_blobs_at) -> Any:
            nonlocal requested_paths
            path_tuple = tuple(paths)
            requested_paths += len(path_tuple)
            return _orig(git_oid, path_tuple)

        def _counting_parse(*args: Any, _orig: Any = orig_parse, **kwargs: Any) -> Any:
            nonlocal parse_calls
            parse_calls += 1
            return _orig(*args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(instance, "blobs_at", _counting_blobs_at)
            mp.setattr(cea_mod, "parse_claim_evidence", _counting_parse)
            hist = service_playbill_get(
                instance,
                request=GetRequest(ref=WI1, detail="history", limit=1),
                access=_ACCESS,
            )

        assert hist.history is not None and hist.history.kind == "subject"
        assert len(hist.history.events) == 1
        ev_item = hist.history.events[0]
        assert isinstance(ev_item, GetFieldReobserved)
        assert ev_item.reason is not None and ev_item.reason.text == "Attach final live B."
        metrics[retired_cycles] = (requested_paths, parse_calls, ev_item.change)
        instance._accepted_history_index.close()

    assert metrics[0] == (5, 1, "reobserved"), metrics
    assert metrics[6] == (5, 1, "reobserved"), metrics
    assert metrics[18] == (5, 1, "reobserved"), metrics
