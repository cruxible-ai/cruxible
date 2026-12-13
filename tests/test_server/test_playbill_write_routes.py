"""POST /write: outcomes over HTTP, refusals included; retired /set and /retire return 404."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from cruxible_core.runtime.playbill_manager import get_playbill_manager
from tests.core_support._write_support import (
    KIND,
    REPORTS,
    cited_captures,
    report_evidence,
    seed_write_vocabulary,
)

WI1 = f"{KIND}/wi-1"


def _seed(client: TestClient, instance_id: str) -> str:
    actor = client.get(f"/api/v1/{instance_id}/whoami").json()["actor_id"]
    seed_write_vocabulary(get_playbill_manager().get(instance_id), actor_id=actor)
    return actor


def _set_body(
    subject: str,
    field: str,
    value: Any,
    *,
    because: str,
    dry_run: bool = False,
    evidence: dict[str, Any] | None = None,
    expect: Any = None,
) -> dict[str, Any]:
    change: dict[str, Any] = {"op": "set", "subject": subject, "field": field, "value": value}
    if evidence is not None:
        change["evidence"] = evidence
    if expect is not None:
        change["expect"] = expect
    body: dict[str, Any] = {"because": because, "changes": [change]}
    if dry_run:
        body["dry_run"] = True
    return body


def test_write_answers_set_add_and_retire_outcomes(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    client, instance_id, _key = playbill_http
    _seed(client, instance_id)
    base = f"/api/v1/{instance_id}"

    first = client.post(
        f"{base}/write",
        json=_set_body(WI1, "status", "ready", because="Checked."),
    )
    assert first.status_code == 200, first.text
    outcome = first.json()
    assert outcome["status"] == "accepted"
    claim = outcome["changes"][0]["claim"]
    assert outcome["changes"][0]["verdict"] == "supported"

    links = client.post(
        f"{base}/write",
        json={
            "because": "Linked.",
            "changes": [
                {"op": "add", "subject": WI1, "field": "governs", "value": f"{KIND}/wi-2"},
                {"op": "add", "subject": WI1, "field": "governs", "value": f"{KIND}/wi-3"},
            ],
        },
    )
    assert links.status_code == 200 and links.json()["status"] == "accepted", links.text

    retired = client.post(
        f"{base}/write",
        json={"because": "Withdrawn.", "changes": [{"op": "retire", "target": claim}]},
    )
    assert retired.status_code == 200 and retired.json()["status"] == "accepted", retired.text
    assert retired.json()["changes"][0]["claim"] == claim


def test_expect_travels_on_write_route(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    client, instance_id, _key = playbill_http
    _seed(client, instance_id)
    base = f"/api/v1/{instance_id}"
    post = lambda body: client.post(f"{base}/write", json=body).json()  # noqa: E731

    first = post(_set_body(WI1, "status", "ready", because="x"))
    assert first["status"] == "accepted", first
    stale = post(_set_body(WI1, "status", "done", because="x", expect="blocked"))
    assert stale["refusal"]["code"] == "cruxible.write.slot_changed", stale
    assert stale["refusal"]["field_path"] == "changes[0].expect"
    added = post(
        {
            "because": "x",
            "changes": [
                {
                    "op": "add",
                    "subject": WI1,
                    "field": "governs",
                    "value": f"{KIND}/wi-2",
                    "expect_absent": True,
                },
                {
                    "op": "set",
                    "subject": WI1,
                    "field": "status",
                    "value": "done",
                    "expect": "ready",
                },
            ],
        }
    )
    assert added["status"] == "accepted", added
    retired = post(
        {
            "because": "x",
            "changes": [
                {
                    "op": "retire",
                    "target": {"subject": WI1, "field": "governs"},
                    "expect": [f"{KIND}/wi-2"],
                }
            ],
        }
    )
    assert retired["status"] == "accepted", retired


def test_the_write_route_takes_a_default_subject(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    client, instance_id, _key = playbill_http
    _seed(client, instance_id)
    base = f"/api/v1/{instance_id}"
    written = client.post(
        f"{base}/write",
        json={
            "because": "x",
            "subject": WI1,
            "changes": [
                {"op": "set", "field": "status", "value": "ready"},
                {"op": "add", "field": "governs", "value": f"{KIND}/wi-2"},
            ],
        },
    ).json()
    assert written["status"] == "accepted", written
    assert {item["subject"] for item in written["changes"]} == {WI1}
    orphan = client.post(
        f"{base}/write",
        json={"because": "x", "changes": [{"op": "set", "field": "status", "value": "done"}]},
    ).json()
    assert orphan["refusal"]["code"] == "cruxible.write.subject_required", orphan


def test_capture_handles_and_contract_evidence_over_http(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _key = playbill_http
    _seed(client, instance_id)
    base = f"/api/v1/{instance_id}"
    evidence = report_evidence(tmp_path, "Count: 3")
    first = client.post(
        f"{base}/write",
        json=_set_body(WI1, "measured", 3, because="x", evidence=evidence),
    ).json()
    assert first["status"] == "accepted", first
    instance = get_playbill_manager().get(instance_id)
    (digest,) = cited_captures(instance, first["changes"][0]["claim"])
    handle = "CAP-" + digest.removeprefix("sha256:")[:12]
    cited = client.post(
        f"{base}/write",
        json=_set_body(
            f"{KIND}/wi-2",
            "measured",
            3,
            because="x",
            evidence={"kind": "capture", "capture": handle},
        ),
    ).json()
    assert cited["changes"][0]["capture"] == handle, cited
    by_contract = client.post(
        f"{base}/write",
        json={
            "because": "x",
            "subject": WI1,
            "changes": [
                {
                    "op": "add",
                    "field": "labels",
                    "value": "counted",
                    "evidence": {"kind": "contract", "contract": REPORTS.identity.name},
                }
            ],
        },
    ).json()
    assert by_contract["changes"][0]["capture"] == handle, by_contract
    short = client.post(
        f"{base}/write",
        json=_set_body(
            WI1,
            "measured",
            3,
            because="x",
            evidence={"kind": "capture", "capture": "CAP-abc"},
        ),
    )
    assert short.status_code == 422


def test_a_refused_write_is_an_outcome_and_a_malformed_one_is_a_422(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    client, instance_id, _key = playbill_http
    _seed(client, instance_id)
    base = f"/api/v1/{instance_id}"

    refused = client.post(
        f"{base}/write",
        json=_set_body(WI1, "status", "dne", because="x", dry_run=True),
    )
    assert refused.status_code == 200, refused.text
    body = refused.json()
    assert body["status"] == "would_refuse"
    assert body["refusal"]["code"] == "cruxible.write.value_not_member"
    assert "blocked, done, ready" in body["refusal"]["message"]

    malformed = client.post(f"{base}/write", json={"because": "x", "changes": []})
    assert malformed.status_code == 422


def test_retired_set_retire_and_claim_retire_routes_are_gone(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    client, instance_id, _key = playbill_http
    base = f"/api/v1/{instance_id}"
    for path in (
        f"{base}/claims/CLM-{'0' * 32}/retire",
        f"{base}/set",
        f"{base}/retire",
        f"{base}/authoring/compile",
        f"{base}/authoring/submit",
        f"{base}/authoring/intents",
        f"{base}/claim-types/proposals",
        f"{base}/capture-contracts/proposals",
    ):
        response = client.post(path, json={})
        assert response.status_code in {404, 405}, (path, response.status_code)


def test_the_openapi_outcome_declares_each_warning_variant(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    client, _instance_id, _key = playbill_http
    schemas = client.get("/openapi.json").json()["components"]["schemas"]
    outcome = schemas["WriteOutcome"]
    items = outcome["properties"]["warnings"]["items"]
    assert items["discriminator"]["propertyName"] == "code"
    verdict = schemas["VerdictNotSupportedWarning"]
    newer = schemas["NewerCaptureNotCitableWarning"]
    retained = schemas["CitationsRetainedWarning"]
    assert "verdict" in verdict["required"] and "capture" not in verdict["properties"]
    assert "capture" in newer["required"] and "verdict" not in newer["properties"]
    assert "retained_citations" in retained["required"] and "verdict" not in retained["properties"]
    assert "WriteWarning" not in schemas


def test_a_cold_write_preview_opens_its_instance_behind_the_guards(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """F-005: the actor is resolved and the instance opened behind the preview's guards."""

    from cruxible_core.server.auth import PRINCIPAL_ID_HEADER
    from tests.support.store_snapshot import assert_writes_nothing

    client, instance_id, _key = playbill_http
    actor = _seed(client, instance_id)
    base = f"/api/v1/{instance_id}"
    body = _set_body(WI1, "status", "ready", because="x", dry_run=True)
    manager = get_playbill_manager()

    def settle() -> None:
        manager.consumer_runner.close()
        for _held_id, held in manager.open_instances():
            held.settled_workspace_advertisement()
        manager.flush_replay_checkpoints()
        manager.clear()
        client.get(f"{base}/head")
        manager.get(instance_id).settled_workspace_advertisement()
        manager.flush_replay_checkpoints()

    for headers in ({}, {PRINCIPAL_ID_HEADER: actor}):
        settle()
        manager.clear()
        cold = assert_writes_nothing(
            [tmp_path], lambda: client.post(f"{base}/write", json=body, headers=headers)
        )
        assert cold.status_code == 200 and cold.json()["status"] == "would_accept", cold.text

        serving = manager.get(instance_id).root / "projections" / "serving.json"
        settle()
        serving.unlink()
        manager.clear()
        refused = assert_writes_nothing(
            [tmp_path], lambda: client.post(f"{base}/write", json=body, headers=headers)
        )
        assert refused.status_code == 409, refused.text
        assert refused.json()["error_code"] == "cruxible.preview.recovery_pending"
        assert not serving.exists()
        client.get(f"{base}/head")  # an ordinary read repairs it
        assert serving.exists()


def test_a_client_ceiling_is_authority_not_wording(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    """Round 2 of gapa-06: an MCP server under CRUXIBLE_MODE sends its cap."""

    from cruxible_client.contracts.principals import EFFECTIVE_PERMISSION_MODE_HEADER

    client, instance_id, _key = playbill_http
    _seed(client, instance_id)
    base = f"/api/v1/{instance_id}"
    governed = {EFFECTIVE_PERMISSION_MODE_HEADER: "governed_write"}

    capped = client.post(
        f"{base}/write",
        json=_set_body(WI1, "status", "ready", because="Checked."),
        headers=governed,
    )
    who = client.get(f"{base}/whoami", headers=governed).json()
    read_only = client.post(
        f"{base}/write",
        json=_set_body(WI1, "status", "done", because="Checked."),
        headers={EFFECTIVE_PERMISSION_MODE_HEADER: "read_only"},
    )
    malformed = client.get(f"{base}/whoami", headers={EFFECTIVE_PERMISSION_MODE_HEADER: "root"})

    assert capped.status_code == 200, capped.text
    outcome = capped.json()
    assert outcome["status"] == "awaiting_approval"
    assert outcome["approval"]["reason"] == "activation_not_permitted"
    assert outcome["approval"]["activate"].startswith("someone who can runs ")
    activate = client.post(
        f"{base}/proposals/{outcome['proposal']['proposal_id']}/activate", headers=governed
    )
    assert activate.status_code == 403, activate.text
    assert activate.json()["error_type"] == "PermissionDeniedError"
    assert who["credential_permission_mode"] == "governed_write"
    assert read_only.status_code == 403, read_only.text
    assert malformed.status_code == 401
    assert client.get(f"{base}/whoami").json()["credential_permission_mode"] == "admin"


def test_claim_definitions_preserve_read_at_optimistic_concurrency(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    """W2A R1 #1: ClaimInput and ClaimRetirementInput definitions pin references to `at`."""

    client, instance_id, _key = playbill_http
    _seed(client, instance_id)
    base = f"/api/v1/{instance_id}"

    # Writer 1 creates the Claim at coordinate A.
    first = client.post(
        f"{base}/write",
        json=_set_body(WI1, "status", "ready", because="Initial state."),
    )
    assert first.status_code == 200 and first.json()["status"] == "accepted", first.text
    short_claim = first.json()["changes"][0]["claim"]
    claim_proof = client.post(f"{base}/get", json={"ref": short_claim, "detail": "proof"}).json()
    claim_id = str(claim_proof["proof"]["envelope"]["identity"]).removeprefix("Claim:")
    coord_a = first.json()["coordinate"]["git_oid"]

    # Writer 2 revises the same Claim, moving head to coordinate B.
    second = client.post(
        f"{base}/write",
        json=_set_body(WI1, "status", "done", because="Concurrent writer update."),
    )
    assert second.status_code == 200 and second.json()["status"] == "accepted", second.text
    coord_b = second.json()["coordinate"]["git_oid"]
    assert coord_b != coord_a

    # ClaimInput revising `claim_id` pinned to stale coordinate A refuses on both preview & submit.
    revise_defn = {
        "kind": "claim",
        "subject": WI1,
        "predicate": f"{KIND}.status",
        "object": {"kind": "literal", "value": "ready"},
        "role": "observation",
        "rationale": "Revise based on coordinate A.",
        "source": {"kind": "self_source", "body": "Revise based on coordinate A."},
        "revises": claim_id,
    }
    for dry_run, expected_status in ((True, "would_refuse"), (False, "refused")):
        res = client.post(
            f"{base}/write",
            json={
                "because": "Stale ClaimInput revision.",
                "at": coord_a,
                "dry_run": dry_run,
                "definitions": [revise_defn],
            },
        )
        assert res.status_code == 200, res.text
        payload = res.json()
        assert payload["status"] == expected_status, payload
        assert payload["refusal"]["code"] == "cruxible.authoring.reference_stale", payload
        assert any(
            d["code"] == "cruxible.authoring.reference_stale"
            for d in payload["frontier"]["diagnostics"]
        )

    # ClaimRetirementInput retiring `claim_id` pinned to stale coordinate A also refuses.
    retire_defn = {
        "kind": "claim_retirement",
        "retires": claim_id,
        "reason": "superseded",
    }
    for dry_run, expected_status in ((True, "would_refuse"), (False, "refused")):
        res = client.post(
            f"{base}/write",
            json={
                "because": "Stale ClaimRetirementInput.",
                "at": coord_a,
                "dry_run": dry_run,
                "definitions": [retire_defn],
            },
        )
        assert res.status_code == 200, res.text
        payload = res.json()
        assert payload["status"] == expected_status, payload
        assert payload["refusal"]["code"] == "cruxible.authoring.reference_stale", payload
        assert any(
            d["code"] == "cruxible.authoring.reference_stale"
            for d in payload["frontier"]["diagnostics"]
        )

    # Retrying with the fresh coordinate B succeeds.
    fresh = client.post(
        f"{base}/write",
        json={
            "because": "Fresh ClaimRetirementInput at B.",
            "at": coord_b,
            "definitions": [retire_defn],
        },
    )
    assert fresh.status_code == 200 and fresh.json()["status"] == "accepted", fresh.text


def test_snapshot_source_definition_dry_run_checks_actual_cas_byte_length(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    """W2A R1 #2: snapshot SourceInput dry-run preserves real CAS length verification."""

    client, instance_id, _key = playbill_http
    _seed(client, instance_id)
    base = f"/api/v1/{instance_id}"
    instance = get_playbill_manager().get(instance_id)
    stored = instance.body_store().store(b"abc")
    assert stored.byte_length == 3

    bad_defn = {
        "kind": "source",
        "source_id": "snap-bad-len",
        "spec": {
            "source_class": "snapshot",
            "body_digest": stored.digest,
            "byte_length": 99,
        },
    }
    preview = client.post(
        f"{base}/write",
        json={
            "because": "Preview bad snapshot length.",
            "dry_run": True,
            "definitions": [bad_defn],
        },
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["status"] == "would_refuse", preview.json()

    submit = client.post(
        f"{base}/write",
        json={"because": "Submit bad snapshot length.", "definitions": [bad_defn]},
    )
    assert submit.status_code == 200, submit.text
    assert submit.json()["status"] == "refused", submit.json()

    good_defn = {
        "kind": "source",
        "source_id": "snap-good-len",
        "spec": {
            "source_class": "snapshot",
            "body_digest": stored.digest,
            "byte_length": 3,
        },
    }
    good_preview = client.post(
        f"{base}/write",
        json={
            "because": "Preview matching snapshot length.",
            "dry_run": True,
            "definitions": [good_defn],
        },
    )
    assert good_preview.status_code == 200 and good_preview.json()["status"] == "would_accept"
    good_submit = client.post(
        f"{base}/write",
        json={"because": "Submit matching snapshot length.", "definitions": [good_defn]},
    )
    assert good_submit.status_code == 200 and good_submit.json()["status"] == "accepted"


def test_an_identical_definition_preflights_and_submits_as_unchanged(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    """W2A R1 #4 (S2): re-proposing an accepted definition answers unchanged; nothing proposed."""

    from tests.support.claim_types import claim_type as build_claim_type

    client, instance_id, _key = playbill_http
    _seed(client, instance_id)
    base = f"/api/v1/{instance_id}"
    defn = {
        "kind": "claim_type",
        "claim_type": build_claim_type(f"{KIND}.idempotent_note").model_dump(mode="json"),
    }

    landed = client.post(
        f"{base}/write",
        json={"because": "Open the idempotent parity slot.", "definitions": [defn]},
    )
    assert landed.status_code == 200, landed.text
    assert landed.json()["status"] == "accepted", landed.json()
    head = client.get(f"{base}/whoami").json()["coordinate"]

    preview = client.post(
        f"{base}/write",
        json={
            "because": "Re-propose identical ClaimType (preview).",
            "dry_run": True,
            "definitions": [defn],
        },
    )
    assert preview.status_code == 200, preview.text
    preview_body = preview.json()
    assert preview_body["status"] == "unchanged", preview_body
    assert preview_body.get("proposal") is None

    submitted = client.post(
        f"{base}/write",
        json={"because": "Re-propose identical ClaimType (submit).", "definitions": [defn]},
    )
    assert submitted.status_code == 200, submitted.text
    body = submitted.json()
    assert body["status"] == "unchanged", body
    assert body.get("proposal") is None
    assert body.get("base") is None
    assert head["git_oid"].startswith(body["coordinate"]["git_oid"])
    assert client.get(f"{base}/whoami").json()["coordinate"] == head

    # W2A R2 #2: mixed no-op write (identical definition + restated live value) agrees
    # across dry_run=True and dry_run=False.
    seed_claim = client.post(
        f"{base}/write",
        json={
            "because": "Set initial note value.",
            "changes": [
                {
                    "op": "set",
                    "subject": WI1,
                    "field": "idempotent_note",
                    "value": "steady",
                    "role": "normative",
                }
            ],
        },
    )
    assert seed_claim.status_code == 200 and seed_claim.json()["status"] == "accepted", (
        seed_claim.json()
    )
    head_after_claim = client.get(f"{base}/whoami").json()["coordinate"]

    mixed_payload = {
        "because": "Set initial note value.",
        "definitions": [defn],
        "changes": [
            {
                "op": "set",
                "subject": WI1,
                "field": "idempotent_note",
                "value": "steady",
                "role": "normative",
            }
        ],
    }
    mixed_preview = client.post(f"{base}/write", json={**mixed_payload, "dry_run": True})
    assert mixed_preview.status_code == 200, mixed_preview.text
    mixed_preview_body = mixed_preview.json()
    assert mixed_preview_body["status"] == "unchanged", mixed_preview_body
    assert mixed_preview_body.get("proposal") is None
    assert mixed_preview_body["changes"][0]["already_live"] is True

    mixed_submit = client.post(f"{base}/write", json=mixed_payload)
    assert mixed_submit.status_code == 200, mixed_submit.text
    mixed_submit_body = mixed_submit.json()
    assert mixed_submit_body["status"] == "unchanged", mixed_submit_body
    assert mixed_submit_body.get("proposal") is None
    assert mixed_submit_body.get("base") is None
    assert mixed_submit_body["changes"][0]["already_live"] is True
    assert client.get(f"{base}/whoami").json()["coordinate"] == head_after_claim
