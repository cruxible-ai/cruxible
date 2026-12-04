"""Idempotent submit and causal CandidateStatus reduction."""

from __future__ import annotations

from pathlib import Path

from cruxible_client.contracts.captures import foreign_source_capture_contract
from cruxible_client.contracts.workspace_advertisement import WorkspaceAdvertisement
from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
from cruxible_core.authoring.store import AuthoringIntentStore
from cruxible_core.proposals.proposals import AuthenticatedActor
from cruxible_core.service.authoring.documents import (
    service_activate_playbill_proposal,
    service_submit_playbill_approval,
)
from tests.core_support._support import initialize_local
from tests.test_authoring.test_authoring_preflight import (
    TIMESTAMP,
    _coordinator,
    _seed_claim_surface,
    _working_payload,
)
from tests.test_ledger.test_activation import _sign


def test_submit_retry_reuses_candidate_and_status_tracks_acceptance(tmp_path: Path) -> None:
    instance, owner = initialize_local(tmp_path)
    _seed_claim_surface(
        instance,
        owner,
        contract=foreign_source_capture_contract("repo.work-items"),
    )
    advertisements = 0
    # Named rather than counted: the approval door refreshes the workspace lane
    # too, so an index would silently move this failure onto a different door.
    failing = False

    def advertise() -> WorkspaceAdvertisement:
        nonlocal advertisements
        advertisements += 1
        if failing:
            raise MemoryError("simulated activation advertisement failure")
        return WorkspaceAdvertisement(
            status="failed",
            workspace_path=str(tmp_path),
            failure_code="fetch_failed",
        )

    instance.bind_workspace_advertiser(advertise, workspace_path=tmp_path)
    coordinator = _coordinator(instance)
    actor = AuthenticatedActor(actor_id="owner")
    intent = coordinator.create(
        actor=actor,
        payload=_working_payload(occurrence_count=1),
        canonical_timestamp=TIMESTAMP,
    ).intent

    first = coordinator.submit(intent.intent_id, actor=actor)
    retry = coordinator.submit(intent.intent_id, actor=actor)

    assert retry.status == first.status
    # Advertisement runs after the response; the settled outcome reports it.
    assert first.workspace_advertisement.status == "scheduled"
    assert retry.workspace_advertisement.status == "scheduled"
    assert instance.settled_workspace_advertisement().failure_code == "fetch_failed"
    assert advertisements >= 1
    assert first.status.state == "ready_to_activate"
    assert first.status.proposal_id is not None
    assert first.status.candidate_digest is not None
    assert first.status.path_to_acceptance[-1].condition == "activation"
    assert first.status.path_to_acceptance[-1].satisfied is False
    assert tuple(item.condition for item in first.status.path_to_acceptance) == ("activation",)

    creator_approval = _sign(
        owner,
        first.status.candidate_digest,
        instance.accepted_coordinate().semantic_root,
    )
    receipt = service_submit_playbill_approval(
        instance,
        proposal_id=first.status.proposal_id,
        attestation=creator_approval.attestation,
        authenticated_submitter="owner",
    )
    retry_receipt = service_submit_playbill_approval(
        instance,
        proposal_id=first.status.proposal_id,
        attestation=creator_approval.attestation,
        authenticated_submitter="owner",
    )
    assert retry_receipt == receipt
    assert coordinator.status(intent.intent_id, actor=actor).state == "ready_to_activate"

    instance.settled_workspace_advertisement()
    failing = True
    activated = service_activate_playbill_proposal(
        instance,
        proposal_id=first.status.proposal_id,
        activated_by="owner",
    )
    assert activated.status == "accepted"
    assert activated.workspace_advertisement.status == "scheduled"
    settled = instance.settled_workspace_advertisement()
    assert settled.status == "failed"
    assert settled.failure_code == "unexpected_failure"
    accepted = coordinator.status(intent.intent_id, actor=actor)
    assert accepted.state == "accepted"
    assert accepted.accepted_generation == activated.accepted_coordinate
    assert coordinator.get(intent.intent_id, actor=actor).intent.candidate_status == accepted
    # (The world's fixture intents that created its Subjects stay where they are.)
    assert intent.intent_id not in {
        item.intent_id for item in coordinator.list_pending(actor=actor).intents
    }


def test_submit_response_loss_recovers_the_same_proposal(tmp_path: Path) -> None:
    instance, owner = initialize_local(tmp_path)
    _seed_claim_surface(
        instance,
        owner,
        contract=foreign_source_capture_contract("repo.work-items"),
    )
    exhaust = instance.root / instance.descriptor.storage.exhaust
    transition_count = 0

    class ResponseLost(RuntimeError):
        pass

    def crash(boundary: str) -> None:
        nonlocal transition_count
        if boundary != "after_transition_event_sync":
            return
        transition_count += 1
        if transition_count == 2:
            raise ResponseLost

    actor = AuthenticatedActor(actor_id="owner")
    failing = AuthoringIntentCoordinator(
        instance=instance,
        store=AuthoringIntentStore(
            exhaust,
            crash_hook=crash,
            token_factory=lambda: "7" * 32,
        ),
        claim_id_factory=lambda: "CLM-" + "8" * 32,
    )
    intent = failing.create(
        actor=actor,
        payload=_working_payload(occurrence_count=1),
        canonical_timestamp=TIMESTAMP,
    ).intent

    try:
        failing.submit(intent.intent_id, actor=actor)
    except ResponseLost:
        pass
    else:  # pragma: no cover - crash-hook contract
        raise AssertionError("submit response-loss hook did not fire")

    resumed = AuthoringIntentCoordinator.for_instance(instance).submit(
        intent.intent_id,
        actor=actor,
    )
    assert resumed.status.state == "ready_to_activate"
    assert resumed.status.proposal_id is not None
    event_paths = tuple(
        (exhaust / "authoring-intents" / intent.intent_id / "events").glob("*.json")
    )
    assert len(event_paths) == 3


def test_revising_a_submitted_intent_is_a_typed_refusal_naming_a_new_intent(
    tmp_path: Path,
) -> None:
    """gapc-21: compile --intent-id / reprepare on a submitted intent answered a bare 500."""

    import pytest

    from cruxible_client.contracts.repairs import RepairOperation
    from cruxible_core.authoring.store import AuthoringIntentRefused
    from cruxible_core.server.errors import error_to_response

    instance, owner = initialize_local(tmp_path)
    _seed_claim_surface(
        instance,
        owner,
        contract=foreign_source_capture_contract("repo.work-items"),
    )
    coordinator = _coordinator(instance)
    actor = AuthenticatedActor(actor_id="owner")
    intent = coordinator.create(
        actor=actor,
        payload=_working_payload(occurrence_count=1),
        canonical_timestamp=TIMESTAMP,
    ).intent
    submitted = coordinator.submit(intent.intent_id, actor=actor)
    assert submitted.status.state == "ready_to_activate"

    with pytest.raises(AuthoringIntentRefused) as refused:
        coordinator.replace_payload(
            intent.intent_id, actor=actor, payload=_working_payload(occurrence_count=1)
        )

    assert refused.value.error_code == "cruxible.authoring.intent_submitted"
    assert str(submitted.status.proposal_id) in str(refused.value)
    status, body = error_to_response(refused.value)
    assert status == 409
    assert body.error_code == "cruxible.authoring.intent_submitted"
    assert body.repair == RepairOperation(operation="cruxible.authoring.compile")
    # Nothing was appended: the intent is still the submitted one.
    assert coordinator.status(intent.intent_id, actor=actor).state == "ready_to_activate"


def test_an_unknown_or_foreign_intent_is_a_typed_refusal(tmp_path: Path) -> None:
    """gapc-22: status/get of an unknown intent id answered a bare 500."""

    import pytest

    from cruxible_client.contracts.repairs import RepairOperation
    from cruxible_core.authoring.store import AuthoringIntentRefused, AuthoringIntentStoreError
    from cruxible_core.server.errors import error_to_response

    instance, owner = initialize_local(tmp_path)
    _seed_claim_surface(
        instance,
        owner,
        contract=foreign_source_capture_contract("repo.work-items"),
    )
    coordinator = _coordinator(instance)
    actor = AuthenticatedActor(actor_id="owner")
    for unknown in ("AIT-" + "0" * 32, "nope", ".."):
        for call in (coordinator.status, coordinator.get, coordinator.preflight):
            with pytest.raises(AuthoringIntentRefused) as refused:
                call(unknown, actor=actor)
            assert refused.value.error_code == "cruxible.authoring.intent_not_found"
            status, body = error_to_response(refused.value)
            assert status == 404
            assert body.repair == RepairOperation(operation="cruxible.authoring.list")
    with pytest.raises(AuthoringIntentRefused, match="intent_not_found"):
        coordinator.replace_payload(
            "AIT-" + "0" * 32, actor=actor, payload=_working_payload(occurrence_count=1)
        )

    intent = coordinator.create(
        actor=actor,
        payload=_working_payload(occurrence_count=1),
        canonical_timestamp=TIMESTAMP,
    ).intent
    with pytest.raises(AuthoringIntentRefused) as foreign:
        coordinator.status(intent.intent_id, actor=AuthenticatedActor(actor_id="other"))
    assert foreign.value.error_code == "cruxible.authoring.intent_other_actor"
    assert error_to_response(foreign.value)[0] == 403
    # Callers that read a missing intent as nothing to do still catch it.
    assert issubclass(AuthoringIntentRefused, AuthoringIntentStoreError)


def test_a_refused_one_shot_submit_lands_as_refused_naming_a_revised_payload(
    tmp_path: Path,
) -> None:
    """gapc-19: a refused submit read `proposed` with a preflight rerun as its next step."""

    from cruxible_client import contracts
    from cruxible_core.service.authoring.landing import service_land_authoring_submit

    instance, owner = initialize_local(tmp_path)
    _seed_claim_surface(
        instance,
        owner,
        contract=foreign_source_capture_contract("repo.work-items"),
    )
    coordinator = _coordinator(instance)
    actor = AuthenticatedActor(actor_id="owner")
    submitted = coordinator.compile_and_submit(
        actor=actor,
        payload=_working_payload(occurrence_count=2),
        canonical_timestamp=TIMESTAMP,
    )
    assert submitted.status.state == "preflight_refused"

    record = service_land_authoring_submit(
        coordinator, actor=actor, submitted=submitted, accept="if_allowed", may_activate=True
    )

    assert isinstance(record.outcome, contracts.AuthoringRefused)
    assert record.outcome.status == "refused"
    assert record.outcome.next == (
        f"cruxible authoring submit '<PAYLOAD>' --intent-id {submitted.intent.intent_id}"
    )
    assert record.status.proposal_id is None


def test_abbreviated_intent_id_prefix_resolves_across_preflight_replace_and_submit(
    tmp_path: Path,
) -> None:
    """F3.1: exact ID, unique abbreviated prefix, ambiguous prefix, and missing prefix."""

    import pytest

    from cruxible_core.authoring.id_prefixes import AmbiguousIdPrefix
    from cruxible_core.authoring.store import AuthoringIntentRefused
    from cruxible_core.server.errors import error_to_response

    instance, owner = initialize_local(tmp_path)
    _seed_claim_surface(
        instance,
        owner,
        contract=foreign_source_capture_contract("repo.work-items"),
    )
    coordinator = _coordinator(instance)
    actor = AuthenticatedActor(actor_id="owner")

    # 1. Exact full ID works.
    exact_intent = coordinator.create(
        actor=actor,
        payload=_working_payload(occurrence_count=1),
        canonical_timestamp=TIMESTAMP,
        intent_id="AIT-" + "1" * 32,
    ).intent
    exact_submitted = coordinator.submit(exact_intent.intent_id, actor=actor)
    assert exact_submitted.status.state == "ready_to_activate"
    assert exact_submitted.intent.intent_id == exact_intent.intent_id

    # 2. Unique 12-hex abbreviated prefix works for preflight, replace_payload, and submit.
    refused_intent = coordinator.create(
        actor=actor,
        payload=_working_payload(occurrence_count=2),
        canonical_timestamp=TIMESTAMP,
        intent_id="AIT-" + "abcdef123456" + "0" * 20,
    ).intent
    short_prefix = refused_intent.intent_id[:16]  # AIT- + 12 hex
    preflighted = coordinator.preflight(short_prefix, actor=actor)
    assert preflighted.verdict == "refused"
    assert preflighted.certificate.intent_id == refused_intent.intent_id

    replaced = coordinator.replace_payload(
        short_prefix,
        actor=actor,
        payload=_working_payload(occurrence_count=1),
    )
    assert replaced.intent.intent_id == refused_intent.intent_id

    submitted = coordinator.submit(short_prefix, actor=actor)
    assert submitted.status.state == "ready_to_activate"
    assert submitted.intent.intent_id == refused_intent.intent_id
    assert submitted.status.proposal_id is not None

    # 3. Ambiguous prefix refuses clearly with all matching candidates.
    base_ambig = _working_payload(occurrence_count=2)
    first_ambig = coordinator.create(
        actor=actor,
        payload=base_ambig.model_copy(update={"rationale": "First ambiguous intent."}),
        canonical_timestamp=TIMESTAMP,
        intent_id="AIT-deadbeef1111" + "a" * 20,
    ).intent
    second_ambig = coordinator.create(
        actor=actor,
        payload=base_ambig.model_copy(update={"rationale": "Second ambiguous intent."}),
        canonical_timestamp=TIMESTAMP,
        intent_id="AIT-deadbeef1111" + "b" * 20,
    ).intent
    ambiguous_prefix = "AIT-deadbeef1111"
    for call in (
        lambda: coordinator.preflight(ambiguous_prefix, actor=actor),
        lambda: coordinator.submit(ambiguous_prefix, actor=actor),
        lambda: coordinator.replace_payload(
            ambiguous_prefix,
            actor=actor,
            payload=_working_payload(occurrence_count=1),
        ),
    ):
        with pytest.raises(AmbiguousIdPrefix) as raised:
            call()
        message = str(raised.value)
        assert "cruxible.id.prefix_ambiguous" in message
        assert first_ambig.intent_id in message
        assert second_ambig.intent_id in message
        status, body = error_to_response(raised.value)
        assert status == 400
        assert body.error_code == "cruxible.id.prefix_ambiguous"

    # 4. Missing prefix refuses cleanly as intent_not_found.
    missing_prefix = "AIT-999988887777"
    with pytest.raises(AuthoringIntentRefused) as missing:
        coordinator.submit(missing_prefix, actor=actor)
    assert missing.value.error_code == "cruxible.authoring.intent_not_found"
    assert error_to_response(missing.value)[0] == 404


def test_cli_authoring_submit_resolves_abbreviated_intent_ids_and_refuses_ambiguous_or_missing(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    """F3.1 CLI roundtrip: emitted abbreviated repair command succeeds without 404."""

    import json
    import re

    import pytest
    from click.testing import CliRunner
    from fastapi.testclient import TestClient

    from cruxible_client import CruxibleClient
    from cruxible_client.authoring.examples import authoring_example
    from cruxible_core.cli.commands import _common
    from cruxible_core.cli.main import cli
    from cruxible_core.runtime.permissions import reset_permissions
    from cruxible_core.runtime.playbill_manager import get_playbill_manager
    from cruxible_core.server.app import create_app
    from cruxible_core.server.credentials import reset_runtime_credential_store
    from cruxible_core.server.registry import get_registry, reset_registry

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    instance_id = "inst_f31_cli"
    url = "http://cruxible-daemon"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(tmp_path / "server-state"))
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "context.json"))
    for name in (
        "CRUXIBLE_SERVER_AUTH",
        "CRUXIBLE_SERVER_BEARER_TOKEN",
        "CRUXIBLE_PRINCIPAL_ID",
        "CRUXIBLE_PRINCIPAL_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()
    try:
        get_registry().create_governed_instance_with_id(instance_id)
        app = create_app()

        def get_client() -> CruxibleClient:
            obj = _common._root_ctx_obj()
            cached = obj.get("_test_client")
            if isinstance(cached, CruxibleClient):
                return cached
            real = CruxibleClient(base_url=url, principal_id=obj.get("principal_id"))
            headers = dict(real._client._client.headers)
            real._client = TestClient(app, base_url=url, headers=headers)  # type: ignore[assignment]
            obj["_test_client"] = real
            return real

        monkeypatch.setattr(_common, "_get_client", get_client)

        def run(*args: str) -> object:
            return CliRunner().invoke(
                cli,
                [
                    "--server-url",
                    url,
                    "--instance-id",
                    instance_id,
                    "--principal-id",
                    "owner",
                    *args,
                ],
            )

        owner_dir = tmp_path / "owner-keys"
        made = run("init", "--key-dir", str(owner_dir), "--principal-id", "owner")
        assert made.exit_code == 0, made.output

        # Build a subject-kind payload, first broken (missing key ClaimType) so preflight refuses.
        good_payload = authoring_example("subject-kind").model_dump(mode="json")
        bad_payload = {
            "kind": "change_set",
            "members": [
                {
                    "kind": "subject_kind",
                    "name": "project.work_item",
                    "description": "Missing its key ClaimType.",
                    "keys": ["project.work_item.slug"],
                    "uniqueness": "unique",
                }
            ],
        }
        # Reuse SubjectKind-only membership so replace_payload accepts the revision.
        fixed_minted_payload = {
            "kind": "change_set",
            "members": [
                {
                    "kind": "subject_kind",
                    "name": "project.work_item",
                    "description": "Fixed minted kind.",
                    "minted": True,
                }
            ],
        }
        bad_file = tmp_path / "bad.json"
        fixed_file = tmp_path / "fixed.json"
        good_file = tmp_path / "good.json"
        bad_file.write_text(json.dumps(bad_payload), encoding="utf-8")
        fixed_file.write_text(json.dumps(fixed_minted_payload), encoding="utf-8")
        good_file.write_text(json.dumps(good_payload), encoding="utf-8")

        # Refused submit prints an abbreviated AIT-<12 hex> handle in the next command.
        refused = run("authoring", "submit", str(bad_file))
        assert refused.exit_code == 1, refused.output
        match = re.search(r"--intent-id (AIT-[0-9a-f]{12})\b", refused.stdout)
        assert match is not None, refused.output
        short_id = match.group(1)

        # Running the emitted repair command with the abbreviated prefix succeeds.
        repaired = run("authoring", "submit", str(fixed_file), "--intent-id", short_id, "--json")
        assert repaired.exit_code == 0, repaired.output
        repaired_data = json.loads(repaired.stdout)
        assert repaired_data["intent"]["intent_id"].startswith(short_id)
        assert repaired_data["outcome"]["status"] == "landed"

        # Compile a second payload and submit by abbreviated prefix without PAYLOAD.
        second_payload = {
            "kind": "change_set",
            "members": [
                {
                    "kind": "subject_kind",
                    "name": "alpha.item",
                    "description": "Second kind.",
                    "minted": True,
                }
            ],
        }
        second_file = tmp_path / "second.json"
        second_file.write_text(json.dumps(second_payload), encoding="utf-8")
        compiled = run("authoring", "compile", str(second_file))
        assert compiled.exit_code == 0, compiled.output
        full_second_id = json.loads(compiled.stdout)["certificate"]["intent_id"]
        submitted_short = run("authoring", "submit", "--intent-id", full_second_id[:16], "--json")
        assert submitted_short.exit_code == 0, submitted_short.output
        assert json.loads(submitted_short.stdout)["intent"]["intent_id"] == full_second_id

        # Compile a third payload and submit by exact full ID.
        third_payload = {
            "kind": "change_set",
            "members": [
                {
                    "kind": "subject_kind",
                    "name": "beta.item",
                    "description": "Third kind.",
                    "minted": True,
                }
            ],
        }
        third_file = tmp_path / "third.json"
        third_file.write_text(json.dumps(third_payload), encoding="utf-8")
        compiled_third = run("authoring", "compile", str(third_file))
        assert compiled_third.exit_code == 0, compiled_third.output
        full_third_id = json.loads(compiled_third.stdout)["certificate"]["intent_id"]
        submitted_exact = run("authoring", "submit", "--intent-id", full_third_id, "--json")
        assert submitted_exact.exit_code == 0, submitted_exact.output
        assert json.loads(submitted_exact.stdout)["intent"]["intent_id"] == full_third_id

        # Missing prefix fails cleanly.
        missing = run("authoring", "submit", "--intent-id", "AIT-123456789abc")
        assert missing.exit_code != 0
        assert "intent_not_found" in missing.output

        # Ambiguous prefix across two staged intents refuses with both candidates named.
        instance = get_playbill_manager().get(instance_id)
        coordinator = AuthoringIntentCoordinator.for_instance(instance)
        actor = AuthenticatedActor(actor_id="owner")
        from cruxible_client.contracts.authoring.inputs import ChangeSetInput, lower_authoring_input

        ambig_a = coordinator.create(
            actor=actor,
            payload=lower_authoring_input(
                ChangeSetInput.model_validate(
                    {
                        "kind": "change_set",
                        "members": [
                            {
                                "kind": "subject_kind",
                                "name": "gamma.item",
                                "description": "Gamma.",
                                "minted": True,
                            }
                        ],
                    }
                )
            ),
            canonical_timestamp=TIMESTAMP,
            intent_id="AIT-cafebabe0000" + "1" * 20,
        ).intent
        ambig_b = coordinator.create(
            actor=actor,
            payload=lower_authoring_input(
                ChangeSetInput.model_validate(
                    {
                        "kind": "change_set",
                        "members": [
                            {
                                "kind": "subject_kind",
                                "name": "delta.item",
                                "description": "Delta.",
                                "minted": True,
                            }
                        ],
                    }
                )
            ),
            canonical_timestamp=TIMESTAMP,
            intent_id="AIT-cafebabe0000" + "2" * 20,
        ).intent
        ambiguous = run("authoring", "submit", "--intent-id", "AIT-cafebabe0000")
        assert ambiguous.exit_code != 0
        assert "cruxible.id.prefix_ambiguous" in ambiguous.output
        assert ambig_a.intent_id in ambiguous.output
        assert ambig_b.intent_id in ambiguous.output
    finally:
        get_playbill_manager().clear()
        reset_runtime_credential_store()
        reset_registry()
        reset_permissions()
