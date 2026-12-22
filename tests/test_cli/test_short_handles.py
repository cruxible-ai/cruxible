"""12-hex handles in human CLI text; ``--full-ids`` and ``--json`` keep every id whole.

Human output names a proposal, a candidate or content digest, a generation and
``CLM-`` / ``RUN-`` / ``RBR-`` / ``AIT-`` / ``CAP-`` / ``INB-`` ids by 12 hex
characters, which the selectors take back (a Claim handle included, in every
command that sends a Claim id). ``--full-ids`` prints them whole and ``--json``
never changes. Values a later command compares exactly stay whole.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import click
import pytest
from click.testing import CliRunner

from cruxible_core.cli.handles import full_ids_option, human_text, short_handles
from cruxible_core.cli.main import cli
from tests.test_proposal_ergonomics_060 import _init, _json, _ok, _run, daemon  # noqa: F401

FULL_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
FULL_CLAIM = re.compile(r"CLM-[0-9a-f]{32}")
FULL_OID = re.compile(r"(?<![0-9a-f])[0-9a-f]{40}(?:[0-9a-f]{24})?(?![0-9a-f])")

PROPOSAL = "sha256:" + "ab" * 32
OTHER_DIGEST = "sha256:" + "cd" * 32
OID = "0123456789abcdef0123456789abcdef01234567"
OID256 = "fedcba9876543210" * 4
CLAIM = "CLM-" + "1234abcd" * 4


# -- the text rule ---------------------------------------------------------------


def test_short_handles_shortens_oids_prefixed_ids_and_only_the_named_digests() -> None:
    text = (
        f"proposal {PROPOSAL} at {OID} ({OID256}); {CLAIM} RUN-{'9' * 32} RBR-{'8' * 32} "
        f"AIT-{'7' * 32} CAP-{'6' * 64} INB-{'5' * 64}; capture {OTHER_DIGEST}"
    )

    assert short_handles(text, (PROPOSAL,)) == (
        f"proposal {'ab' * 6} at {OID[:12]} ({OID256[:12]}); CLM-1234abcd1234 "
        f"RUN-{'9' * 12} RBR-{'8' * 12} AIT-{'7' * 12} CAP-{'6' * 12} INB-{'5' * 12}; "
        f"capture {OTHER_DIGEST}"
    )
    # A handle, None or a non-digest named as a digest changes nothing.
    assert short_handles("CLM-1234abcd1234", (None, "x")) == "CLM-1234abcd1234"


def test_short_handles_keeps_what_a_later_command_compares_exactly() -> None:
    kept = [
        f"Candidate: {PROPOSAL}",
        f"cruxible proposal approve X --candidate-digest {PROPOSAL}",
        f"next: --cursor {OID}",
        f'cruxible write - <<< \'{{"changes": [{{"op": "retire", "target": "{CLAIM}"}}]}}\'',
        f"Capture:{PROPOSAL}",
        f"refs/proposals/owner/intent-{OID}",
        f"claims/12/{CLAIM}.json",
        f"NOTE-{'4' * 32}",
        f"ChangeSet:{'ab' * 32}",
        f"{OID}..{OID}",
        f"  | merged at {OID} ({CLAIM})",
        f"cited notes.md#Notes/{OID}",
        f"value: merged at {OID}",
        f"rationale: verified {OID}",
    ]
    for text in kept:
        assert short_handles(text, (PROPOSAL,)) == text, text
    # block repin --claim accepts 12-hex handles and kind/id#field now.
    assert (
        short_handles(f"cruxible block repin F B --claim {CLAIM}", (PROPOSAL,))
        == "cruxible block repin F B --claim CLM-1234abcd1234"
    )


def test_render_get_short_id_keeps_claim_values_and_cited_headings_whole() -> None:
    from cruxible_client.contracts.get_reads import (
        GetCitedSection,
        GetClaimCard,
        GetCoordinate,
        GetResult,
        GetSubjectCard,
        GetSubjectClaim,
    )
    from cruxible_client.contracts.get_text import render_get

    coord = GetCoordinate(git_oid=OID[:12], generation=1)
    now = datetime(2026, 11, 28, tzinfo=UTC)
    sha_value = f"merged at {OID}"
    range_value = f"{OID}..{OID}"
    subject_res = GetResult(
        ref="dev.batch/b1",
        kind="subject",
        detail="summary",
        coordinate=coord,
        evaluation_time=now,
        card=GetSubjectCard(
            subject="dev.batch/b1",
            kind="dev.batch",
            lifecycle="live",
            claims=(
                GetSubjectClaim(
                    predicate="landed_at",
                    claim=CLAIM,
                    value=sha_value,
                    flags=(),
                ),
                GetSubjectClaim(
                    predicate="code_range",
                    claim=CLAIM,
                    value=range_value,
                    flags=(),
                ),
            ),
            cited=(GetCitedSection(file="notes.md", section=("Notes", OID)),),
            incoming_count=0,
            next=(f"cruxible get {CLAIM} --detail evidence",),
        ),
    )
    rendered = render_get(subject_res, short_id=lambda s: short_handles(s, (s,)))
    assert rendered is not None
    assert sha_value in rendered
    assert range_value in rendered
    assert f"cited notes.md#Notes/{OID}" in rendered
    assert "next: cruxible get CLM-1234abcd1234 --detail evidence" in rendered

    claim_res = GetResult(
        ref=CLAIM,
        kind="claim",
        detail="summary",
        coordinate=coord,
        evaluation_time=now,
        card=GetClaimCard(
            claim=CLAIM,
            subject="dev.batch/b1",
            predicate="landed_at",
            predicate_full="dev.batch.landed_at",
            value=sha_value,
            status="active",
            verdict="supported",
            revision=1,
            next=(f"cruxible get {CLAIM} --detail evidence",),
        ),
    )
    rendered_claim = render_get(claim_res, short_id=lambda s: short_handles(s, (s,)))
    assert rendered_claim is not None
    assert sha_value in rendered_claim
    assert "CLM-1234abcd1234  verdict=supported" in rendered_claim


def test_only_a_command_taking_full_ids_shows_handles() -> None:
    @click.command()
    @full_ids_option
    def opted() -> None:
        click.echo(human_text(f"{PROPOSAL} {CLAIM}", (PROPOSAL,)))

    @click.command()
    def plain() -> None:
        click.echo(human_text(f"{PROPOSAL} {CLAIM}", (PROPOSAL,)))

    assert CliRunner().invoke(opted, []).output == f"{'ab' * 6} CLM-1234abcd1234\n"
    assert CliRunner().invoke(opted, ["--full-ids"]).output == f"{PROPOSAL} {CLAIM}\n"
    assert CliRunner().invoke(plain, []).output == f"{PROPOSAL} {CLAIM}\n"
    # Outside any command (an SDK caller), text is unchanged.
    assert human_text(f"{PROPOSAL} {CLAIM}", (PROPOSAL,)) == f"{PROPOSAL} {CLAIM}"


# -- commands over a real daemon -------------------------------------------------


def test_init_and_kit_status_name_the_waiting_base_kit_by_its_handle(daemon: Path) -> None:  # noqa: F811
    handle = _init(daemon)
    assert re.fullmatch(r"[0-9a-f]{12}", handle), handle

    status = _ok("kit", "status", "--offline")
    assert f"proposal {handle}\n" in status.stdout
    assert f"cruxible proposal approve {handle} --signer-id" in status.stdout
    assert not FULL_DIGEST.search(status.stdout)

    full = _ok("kit", "status", "--offline", "--full-ids").stdout
    (proposal_id,) = set(FULL_DIGEST.findall(full))
    assert proposal_id.startswith(f"sha256:{handle}")
    as_json = _json(_ok("kit", "status", "--offline", "--json"))
    assert as_json["resumes"][0]["proposal_id"] == proposal_id


def test_review_approve_and_next_print_handles_and_full_ids_on_request(daemon: Path) -> None:  # noqa: F811
    handle = _init(daemon)

    queue = _ok("next", principal="reviewer").stdout
    assert f"proposal_awaiting_approval  {handle}" in queue
    assert f"repair: cruxible proposal approve {handle} --signer-id reviewer" in queue
    full_queue = _ok("next", "--full-ids", principal="reviewer").stdout
    assert f"sha256:{handle}" in full_queue

    review = _ok("proposal", "review", handle, principal="reviewer").stdout
    assert f"Proposal: {handle}\n" in review
    # The candidate stays whole: proposal approve --candidate-digest compares it exactly.
    (candidate,) = re.findall(r"Candidate: (sha256:[0-9a-f]{64})", review)

    approved = _ok("proposal", "approve", handle, "--yes", principal="reviewer").stdout
    assert f"Signing {candidate[7:19]} ({handle}): " in approved
    assert f"Approved {candidate[7:19]} ({handle}) as reviewer" in approved
    assert re.search(r"Activated at [0-9a-f]{12}\n", approved), approved
    assert not FULL_DIGEST.search(approved) and not FULL_OID.search(approved)

    installed = _ok("kit", "status", "--offline").stdout
    assert re.search(r"content [0-9a-f]{12}; ", installed), installed
    assert not FULL_DIGEST.search(installed)


def test_approve_full_ids_prints_the_candidate_proposal_and_generation_whole(
    daemon: Path,  # noqa: F811
) -> None:
    handle = _init(daemon)

    approved = _ok(
        "proposal", "approve", handle, "--yes", "--full-ids", principal="reviewer"
    ).stdout

    assert re.search(rf"Approved sha256:[0-9a-f]{{64}} \(sha256:{handle}[0-9a-f]{{52}}\)", approved)
    assert re.search(r"Activated at [0-9a-f]{40}(?:[0-9a-f]{24})?\n", approved), approved


def test_withdraw_and_reject_name_the_proposal_by_its_handle(daemon: Path) -> None:  # noqa: F811
    from tests.test_proposal_ergonomics_060 import _propose_subject_kind

    base = _init(daemon)
    _ok("proposal", "approve", base, "--yes", principal="reviewer")
    withdrawn = _propose_subject_kind(daemon, "alpha.item")
    rejected = _propose_subject_kind(daemon, "beta.item")

    out = _run("proposal", "withdraw", withdrawn[7:19], "--reason", "No.", principal="owner")
    assert out.exit_code == 0, out.output
    assert f"withdrawn  {withdrawn[7:19]}  " in out.stdout and withdrawn not in out.stdout
    out = _run(
        "proposal", "reject", rejected[7:19], "--reason", "No.", "--full-ids", principal="reviewer"
    )
    assert out.exit_code == 0, out.output
    assert f"rejected  {rejected}  " in out.stdout


def _accepted_kind(daemon: Path) -> None:  # noqa: F811
    """A self-approving instance with the example Subject kind accepted."""

    from cruxible_client.authoring.examples import authoring_example

    made = _run("init", "--principal-id", "owner")
    assert made.exit_code == 0, made.output
    example = authoring_example("subject-kind").model_dump(mode="json")
    path = daemon / "kind.json"
    path.write_text(
        json.dumps({"because": "Declare example SubjectKind.", "definitions": example["members"]})
    )
    written = _json(_ok("write", str(path), "--json", principal="owner"))
    assert written["status"] == "accepted", written


def test_write_get_and_the_claim_commands_round_trip_a_claim_handle(daemon: Path) -> None:  # noqa: F811
    _accepted_kind(daemon)
    _ok("set", "project.work_item/wi-1", "slug", "wi-1", "--because", "First.")
    _ok("set", "project.work_item/wi-2", "slug", "wi-2", "--because", "Second.")
    json_claim = _json(_ok("get", "project.work_item/wi-1", "--json"))["card"]["claims"][0]["claim"]
    claim = _json(_ok("get", "project.work_item/wi-1", "--full-ids", "--json"))["card"]["claims"][
        0
    ]["claim"]
    assert FULL_CLAIM.fullmatch(claim) and json_claim == claim
    handle = claim[:16]

    card = _ok("get", handle).stdout
    assert f"{handle}  verdict=" in card and claim not in card
    assert f"next: cruxible get {handle} --detail evidence" in card
    assert claim in _ok("get", handle, "--full-ids").stdout
    assert _json(_ok("get", handle, "--json"))["card"]["claim"] == claim
    assert _json(_ok("get", handle, "--full-ids", "--json"))["card"]["claim"] == claim
    history = _ok("get", "project.work_item/wi-1", "--detail", "history").stdout
    assert f"[{handle}]" in history and not FULL_OID.search(history)
    for flag in ("--full-ids", "--json"):
        assert claim in _ok("get", "project.work_item/wi-1", "--detail", "history", flag).stdout
        assert claim in _ok("query", "project.work_item", "--claims", flag).stdout

    # set --based-on, retire and their text take the handle back.
    pinned = _run(
        "set", "project.work_item/wi-2", "slug", "wi-3", "--because", "Third.", "--based-on", handle
    )
    assert pinned.exit_code == 0, pinned.output
    assert f"based on {handle}" in pinned.stdout
    assert not FULL_CLAIM.search(pinned.stdout)
    written = _json(_ok("get", "project.work_item/wi-2", "--full-ids", "--json"))["card"]["claims"][
        0
    ]["claim"]
    full = _run(
        "set",
        "project.work_item/wi-2",
        "slug",
        "wi-4",
        "--because",
        "Fourth.",
        "--dry-run",
        "--full-ids",
    )
    assert written in full.stdout
    as_json = json.loads(
        _ok("set", "project.work_item/wi-2", "slug", "wi-5", "--because", "Fifth.", "--json").stdout
    )
    assert FULL_CLAIM.fullmatch(as_json["changes"][0]["claim"])
    as_full_json = json.loads(
        _ok(
            "set",
            "project.work_item/wi-2",
            "slug",
            "wi-6",
            "--because",
            "Sixth.",
            "--full-ids",
            "--json",
        ).stdout
    )
    assert FULL_CLAIM.fullmatch(as_full_json["changes"][0]["claim"])

    retired = _run("retire", handle, "--because", "Wrong.")
    assert retired.exit_code == 0, retired.output
    assert f"retire project.work_item/wi-1 slug: wi-1  [{handle}]" in retired.stdout


def test_block_repin_resolves_a_claim_handle_and_stamps_the_full_id(daemon: Path) -> None:  # noqa: F811
    from tests.test_client.test_playbill_projection_repin import _workspace

    _accepted_kind(daemon)
    _ok("set", "project.work_item/wi-1", "slug", "wi-1", "--because", "First.")
    claim = _json(_ok("get", "project.work_item/wi-1", "--json"))["card"]["claims"][0]["claim"]
    assert FULL_CLAIM.fullmatch(claim)
    workspace = daemon / "pages"
    workspace.mkdir()
    page = _workspace(workspace)
    result = _json(
        _ok(
            "block",
            "repin",
            page.name,
            "summary",
            "--claim",
            claim[:16],
            "--workspace-root",
            str(workspace),
            "--json",
            principal="owner",
        )
    )
    assert result["backing"][0]["identity"]["name"] == claim


def test_an_unknown_claim_handle_refuses_before_any_write(daemon: Path) -> None:  # noqa: F811
    _accepted_kind(daemon)

    refused = _run("retire", "CLM-ffff", "--because", "Wrong.")

    assert refused.exit_code != 0
    assert "CLM-ffff" in refused.output


def test_runbook_run_names_its_run_steps_and_proposals_by_their_handles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cruxible_client.contracts.runbooks import (
        ActionTarget,
        RunbookRunResult,
        RunbookStepOutcome,
    )

    at = datetime(2026, 11, 1, tzinfo=UTC)
    result = RunbookRunResult(
        run_id="RBR-" + "1" * 32,
        runbook="test.daily",
        runbook_artifact_digest="sha256:" + "0" * 64,
        mode="manual",
        started_at=at,
        finished_at=at,
        status="completed",
        steps=(
            RunbookStepOutcome(
                step=1,
                target=ActionTarget(action="evidence.sweep"),
                status="fired",
                run_id="RUN-" + "2" * 32,
                proposal_ids=(PROPOSAL,),
                event_id=1,
            ),
        ),
    )

    class Client:
        def run_runbook(self, instance_id: str, runbook: str) -> Any:
            return result

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: Client())
    base = ["--server-url", "http://server", "--instance-id", "inst_runbook"]

    text = CliRunner().invoke(cli, [*base, "runbook", "run", "test.daily"])
    assert text.exit_code == 0, text.output
    assert f"[RBR-{'1' * 12}]" in text.stdout
    assert f"RUN-{'2' * 12}, proposal {'ab' * 6}" in text.stdout
    full = CliRunner().invoke(cli, [*base, "runbook", "run", "test.daily", "--full-ids"])
    assert f"[RBR-{'1' * 32}]" in full.stdout and PROPOSAL in full.stdout
    as_json = json.loads(
        CliRunner().invoke(cli, [*base, "runbook", "run", "test.daily", "--json"]).stdout
    )
    assert as_json["run_id"] == "RBR-" + "1" * 32
    assert as_json["steps"][0]["proposal_ids"] == [PROPOSAL]
