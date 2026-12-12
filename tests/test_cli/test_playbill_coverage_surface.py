"""End-to-end proof that coverage is delivered through the reference surface.

§11.7 makes the CLI and the file-based context floor the reference surface, so
this drives the whole thing through ``cruxible ...`` argv against a served
instance: govern some exact bytes, export the floor with its coverage boundary,
put those bytes in a working file, resolve coverage over it, then edit the file
and resolve again.

Two authoring inputs, two reachable answers
-------------------------------------------
`DirectByteSpanSelection` cites CAS, and a CAS reference deliberately names no
logical source, so by §11.6.1 a byte match at a *working* source is a labeled
`content_equivalent` candidate and nothing stronger. That is the first test
below, and it is not a gap: content-addressed evidence really does name no place
an edit could move content within.

`DirectForeignSourceSelection` (PC-G-H1) cites one. It commits to exactly the
bytes a proposer presented and binds them to a declared *logical* external
source under a per-source self-asserted CaptureContract, which is what makes
`exact` and `drifted` reachable end to end from the served surface: the same
selection stays `exact` after it moves inside its source, becomes `drifted` when
its bytes change, and stays a labeled candidate when identical bytes appear
under a different logical source. Before that slice both states were
structurally unreachable from any served operation -- `build_ledger_capture` and
the external acquisition path produced logical-source-bound Captures and nothing
served called them.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from cruxible_client.contracts.authoring.inputs import (
    ClaimInput,
    LiteralObjectInput,
    SelfSourceInput,
    WorkingSelectionInput,
)
from cruxible_client.contracts.captures import (
    COORDINATOR_SELF_SOURCE_CONTRACT_ID,
)
from cruxible_client.contracts.policies import (
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
)
from cruxible_core.cli.main import cli
from cruxible_core.coverage.render import BATCH_SUMMARY_PREFIX
from tests.core_support._claim_type_support import claim_type_input_from_artifact
from tests.core_support._knowledge_loop_support import SUBJECT_KIND
from tests.core_support._subject_kind_support import create_by_slug_input
from tests.test_claims.test_claims import _claim_type
from tests.test_cli.test_playbill_knowledge_loop_smoke import (  # noqa: F401
    _author_and_accept,
    _Cli,
    _proposal_id,
    _write,
    served_cli,
)

GOVERNED_BYTES = (
    b"# Migration handbook\n\nThe reviewer accepted the migration plan on the second reading.\n"
)
WORKING_PATH = "docs/handbook.md"
WORKING_SOURCE = "external:workspace.handbook"

# The foreign corpus: a file this instance has never governed as a Document, the
# span inside it a Claim is about, and the logical name the harness declares it
# under on both the accepted and the working side.
GOVERNED_LINE = b"The reviewer accepted the migration plan on the second reading.\n"
FOREIGN_PREAMBLE = b"# Foreign migration handbook\n\n"
FOREIGN_TRAILER = b"\nFiled by the migration working group.\n"
FOREIGN_BYTES = FOREIGN_PREAMBLE + GOVERNED_LINE + FOREIGN_TRAILER
FOREIGN_PATH = "corpus/handbook.md"
FOREIGN_IDENTITY = "corpus.handbook"
FOREIGN_SOURCE = f"external:{FOREIGN_IDENTITY}"
COPY_PATH = "corpus/handbook-copy.md"
COPY_IDENTITY = "corpus.handbook-copy"
COPY_SOURCE = f"external:{COPY_IDENTITY}"


def _bootstrap(cruxible: _Cli, tmp_path: Path) -> None:
    cruxible.json("--server-url", "http://cruxible", "host", "create")
    cruxible.bootstrap(tmp_path)
    # Git init follows bootstrap so TCP host attachment and in-tree custody stay refused.
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)


def _govern_the_bytes(cruxible: _Cli, tmp_path: Path) -> str:
    """Store exact bytes and accept one Claim whose Capture cites exactly them."""

    claim_type = _claim_type()
    proposed = cruxible.json(
        "claim-type",
        "propose",
        "--input",
        _write(tmp_path / "claim-type.json", claim_type_input_from_artifact(claim_type)),
        "--name",
        "seed-claim-type",
    )
    # The propose lands it: policy and this caller allow it (one landing rule).
    assert proposed["proposal"]["outcome"]["status"] == "landed", proposed

    _author_and_accept(
        cruxible,
        tmp_path / "subject-input.json",
        create_by_slug_input(SUBJECT_KIND, "wi-42", declare=True).model_dump(mode="json"),  # type: ignore[attr-defined]
    )

    authoring = ClaimInput(
        kind="claim",
        subject="project.work_item/wi-42",
        predicate=claim_type.predicate,
        object=LiteralObjectInput(kind="literal", value="ready"),
        role="observation",
        rationale="The handbook records the reviewer's acceptance.",
        source=SelfSourceInput(
            kind="self_source",
            body=GOVERNED_BYTES.decode("utf-8"),
        ),
    )
    submitted = cruxible.json(
        "authoring",
        "submit",
        "--no-accept",
        _write(tmp_path / "claim.json", authoring.model_dump(mode="json")),
    )
    cruxible.accept(str(submitted["status"]["proposal_id"]))
    return f"Claim:{submitted['intent']['semantic_identity']}"


def _govern_a_foreign_span(
    cruxible: _Cli,
    tmp_path: Path,
    *,
    identity: str = FOREIGN_IDENTITY,
) -> str:
    """Accept one Claim whose Capture binds a span of a foreign *logical* source.

    The proposer presents the whole foreign file's bytes through the ordinary
    body store, then points at the one line the Claim is about. The daemon
    fetched nothing, so the Capture it builds is self-asserted -- but it cites
    `external:corpus.handbook` rather than a content digest, which is what makes
    the span's later fate measurable.

    ``identity`` is the logical source the Claim is authored against, and it is
    a parameter because it is exactly the string a working binding must later
    declare: the coverage hook suite governs a span under the identity its
    configured normalizer produces, and the two sides agreeing is the whole
    coupling.
    """

    claim_type = _claim_type().model_copy(
        update={
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(
                rules=(
                    # Own words and workspace citations, as the short form
                    # lowers them (a per-file rule is no longer authored).
                    ClaimEvidenceAdmissionRule(
                        rule_id="self",
                        claim_roles=("observation",),
                        capture_contracts=(COORDINATOR_SELF_SOURCE_CONTRACT_ID,),
                        capture_contract_families=("workspace_file",),
                        admission="direct",
                        subject_binding="exact_claim_subject",
                    ),
                )
            )
        }
    )
    proposed = cruxible.json(
        "claim-type",
        "propose",
        "--input",
        _write(
            tmp_path / "foreign-claim-type.json",
            claim_type_input_from_artifact(claim_type, source_ids=(identity,)),
        ),
        "--name",
        "seed-claim-type",
    )
    # The propose lands it: policy and this caller allow it (one landing rule).
    assert proposed["proposal"]["outcome"]["status"] == "landed", proposed

    _author_and_accept(
        cruxible,
        tmp_path / "foreign-subject-input.json",
        create_by_slug_input(SUBJECT_KIND, "wi-77", declare=True).model_dump(mode="json"),  # type: ignore[attr-defined]
    )

    authoring = ClaimInput(
        kind="claim",
        subject="project.work_item/wi-77",
        predicate=claim_type.predicate,
        object=LiteralObjectInput(kind="literal", value="done"),
        role="observation",
        rationale="The foreign handbook records the reviewer's acceptance.",
        source=WorkingSelectionInput(
            kind="working_selection",
            source_id=identity,
        ),
        citation_role="evidence",
    )
    stub = _write(tmp_path / "foreign-claim.json", authoring.model_dump(mode="json"))
    # The presented file is catalogued, evidence-only, under the stub's source name.
    catalog = tmp_path / "presented-workspace" / ".cruxible" / "files.yaml"
    catalog.parent.mkdir(parents=True, exist_ok=True)
    (catalog.parent.parent / "presented.md").write_bytes(FOREIGN_BYTES)
    catalog.write_text(
        "tag: playbill-source-catalog-v1\ncatalog_kind: portable\nentries:\n"
        f"  - name: {identity}\n    locator: presented.md\n",
        encoding="utf-8",
    )
    preflight = cruxible.json(
        "authoring",
        "bind",
        "--file",
        str(catalog.parent.parent / "presented.md"),
        "--workspace-root",
        str(catalog.parent.parent),
        "--anchor",
        GOVERNED_LINE.decode("utf-8").strip(),
        "--payload-file",
        stub,
    )
    submitted = cruxible.json(
        "authoring",
        "submit",
        "--no-accept",
        "--intent-id",
        str(preflight["certificate"]["intent_id"]),
    )
    cruxible.accept(str(submitted["status"]["proposal_id"]))
    return f"Claim:{submitted['intent']['semantic_identity']}"


def _resolve_foreign(
    cruxible: _Cli,
    workspace: Path,
    *binds: str,
) -> tuple[str, dict[str, Any]]:
    """Resolve the declared foreign working set in both output modes."""

    argv: tuple[str, ...] = ("coverage", "resolve", "--root", str(workspace))
    for entry in binds or (f"{FOREIGN_PATH}={FOREIGN_SOURCE}",):
        path, _, _ = entry.partition("=")
        argv = (*argv, "--bind", entry, "--file", path)
    return cruxible.run(*argv).stdout, cruxible.json(*argv)


def _card_for(payload: dict[str, Any], source: str) -> dict[str, Any]:
    """The single card the named logical source's span resolved to."""

    span = next(
        item
        for item in payload["spans"]
        if f"{item['request']['source']['plane']}:{item['request']['source']['identity']}" == source
    )
    assert len(span["cards"]) == 1, span["cards"]
    return dict(span["cards"][0])


def _resolve(cruxible: _Cli, workspace: Path, *extra: str) -> tuple[str, dict[str, Any]]:
    """Run one `coverage resolve` in both output modes over the same working set."""

    argv = (
        "coverage",
        "resolve",
        "--root",
        str(workspace),
        "--bind",
        f"{WORKING_PATH}={WORKING_SOURCE}",
        "--file",
        WORKING_PATH,
        *extra,
    )
    return cruxible.run(*argv).stdout, cruxible.json(*argv)


def test_cli_delivers_coverage_for_a_governed_working_file_and_drops_it_on_edit(
    served_cli: _Cli,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cruxible = served_cli
    _bootstrap(cruxible, tmp_path)
    claim_identity = _govern_the_bytes(cruxible, tmp_path)

    # 1. The floor's opt-in discovery part carries its own coverage boundary,
    #    enumerated like every other floor file.
    monkeypatch.chdir(tmp_path)
    floor = tmp_path / ".cruxible/floor"
    default = cruxible.json("floor", "export")
    default_checksums = json.loads((floor / "checksums.json").read_text(encoding="utf-8"))
    assert default["file_count"] == len(default_checksums["files"])
    assert "coverage-manifest.json" not in {item["path"] for item in default_checksums["files"]}
    exported = cruxible.json("floor", "export", "--force", "--with-discovery")
    exported_checksums = json.loads((floor / "checksums.json").read_text(encoding="utf-8"))
    boundary = json.loads((floor / "coverage-manifest.json").read_text(encoding="utf-8"))
    assert exported["file_count"] == len(exported_checksums["files"])
    assert "coverage-manifest.json" in {item["path"] for item in exported_checksums["files"]}
    assert boundary["format"] == "playbill-coverage-manifest-v2"
    assert boundary["coordinate"] == exported["coordinate"]
    assert boundary["completeness"] == "complete"
    assert boundary["epoch"] is None
    assert boundary["exact_bytes_commitment_count"] > 0

    # 2. The governed bytes, sitting in a working file the agent is looking at.
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    working = workspace / WORKING_PATH
    working.write_bytes(GOVERNED_BYTES)

    human, payload = _resolve(cruxible, workspace)

    assert payload["tag"] == "playbill-coverage-result-v3"
    assert payload["summary"] == {
        "tag": "playbill-coverage-batch-summary-v3",
        "exact": 0,
        "drifted": 0,
        "candidate": 1,
        "none": 0,
        "returned_spans": 1,
        "omitted_card_count": 0,
    }
    card = payload["spans"][0]["cards"][0]
    # The card names the accepted Claim and the accepted coordinate it points
    # at, and it grants that working file nothing.
    assert claim_identity.endswith(Path(card["claim_addresses"][0]["artifact_path"]).stem)
    assert card["at"] == payload["at"]
    assert card["grants_mutation_authority"] is False
    assert card["resolves_equivalence"] is False
    assert card["tag"] == "playbill-coverage-card-v2"
    assert len(card["citation_associations"]) == 1
    reference = card["citation_associations"][0]["reference"]
    assert "legacy_semantics" not in reference
    assert reference["origin"] == "self_source"
    # Content-addressed accepted evidence names no logical source, so identical
    # bytes at a working occurrence are labeled, never inherited.
    assert card["match_basis"] == "content_equivalent"
    assert list(card["reason_codes"]) == ["foreign_occurrence"]

    lines = human.strip().splitlines()
    # A card line names the working path and the Claim; digests stay in --json.
    assert lines[0].startswith(f"candidate  {WORKING_PATH}:")
    claim = Path(card["claim_addresses"][0]["artifact_path"]).stem
    # The served Claim line leads: subject, field and value, then the short id.
    assert f"[{claim[:16]}]" in lines[0] and " = " in lines[0]
    assert lines[0].endswith("[foreign_occurrence]")
    assert "sha256:" not in lines[0] and ".json" not in lines[0]
    assert lines[-3] == (
        "Cruxible coverage: spans 0 exact, 0 drifted, 1 candidates, 0 none; "
        "cards 0 exact, 0 drifted, 1 candidates"
    )
    assert lines[-2].startswith("coverage partial for 1 returned spans at generation ")
    assert lines[-1] == "omitted cards: 0, truncated spans: 0"

    # 3. Edit the governed span in the working copy. The answer goes away in the
    #    same turn, without compiling, proposing, or accepting anything.
    working.write_bytes(GOVERNED_BYTES.replace(b"accepted", b"rejected"))

    edited_human, edited = _resolve(cruxible, workspace)

    assert edited["summary"]["candidate"] == 0
    assert edited["summary"]["none"] == 1
    assert edited["spans"][0]["cards"] == []
    # Default served resolve is scoped (only_observed_sources=True), so when an
    # accepted exact_bytes self-source Capture was omitted from the scoped index
    # it reports partial coverage rather than claiming a factual absence.
    assert edited["spans"][0]["absence_is_factual"] is False
    assert edited["spans"][0]["health"] == "partial"
    assert edited["spans"][0]["coverage"]["reason_codes"] == ["evidence_index_truncated"]
    assert edited["health"] == "partial"
    assert edited["epoch"] == 0
    assert edited["manifest_digest"] != payload["manifest_digest"]

    # Partial health renders an explicit boundary line rather than reading as silence.
    edited_lines = edited_human.strip().splitlines()
    assert edited_lines[0] == f"partial  {WORKING_SOURCE}  [evidence_index_truncated]"
    assert edited_lines[1] == (
        "Cruxible coverage: spans 0 exact, 0 drifted, 0 candidates, 1 none; "
        "cards 0 exact, 0 drifted, 0 candidates"
    )
    assert edited_lines[2].startswith("coverage partial for 1 returned spans at generation ")

    # 4. Nothing about accepted state moved: the coordinate is the one the
    #    Claim was accepted at, and coverage appended no receipt to reach it.
    assert edited["at"] == exported["coordinate"]

    # 5. Embedded self-source passage between a heading and footer: default
    #    scoped resolve never falsely reports absence_is_factual=True, while
    #    explicit full-instance resolve (only_observed_sources=False) finds
    #    the content_equivalent candidate and proves absence once edited away.
    from cruxible_core.coverage.adapter import observe_working_source
    from cruxible_core.coverage.contracts import LogicalSourceIdentity
    from cruxible_core.runtime.playbill_manager import get_playbill_manager
    from cruxible_core.service.discovery.coverage import service_resolve_playbill_coverage

    instance = get_playbill_manager().get(payload["instance_id"])
    embedded_source = LogicalSourceIdentity(plane="external", identity="workspace.other")
    embedded_bytes = b"# Heading\n\n" + GOVERNED_BYTES + b"\nFooter\n"
    embedded_obs = observe_working_source(embedded_source, embedded_bytes)

    scoped_embedded = service_resolve_playbill_coverage(
        instance,
        instance_id=payload["instance_id"],
        observations=(embedded_obs,),
    )
    assert scoped_embedded.health == "partial"
    assert scoped_embedded.spans[0].absence_is_factual is False
    assert "evidence_index_truncated" in scoped_embedded.spans[0].coverage.reason_codes

    full_embedded = service_resolve_playbill_coverage(
        instance,
        instance_id=payload["instance_id"],
        observations=(embedded_obs,),
        only_observed_sources=False,
    )
    assert full_embedded.health == "complete"
    assert full_embedded.spans[0].match_state == "candidate"
    assert full_embedded.spans[0].cards[0].match_basis == "content_equivalent"

    absent_obs = observe_working_source(
        embedded_source,
        embedded_bytes.replace(b"accepted", b"rejected"),
    )
    full_absent = service_resolve_playbill_coverage(
        instance,
        instance_id=payload["instance_id"],
        observations=(absent_obs,),
        only_observed_sources=False,
    )
    assert full_absent.health == "complete"
    assert full_absent.spans[0].match_state == "none"
    assert full_absent.spans[0].absence_is_factual is True


def test_cli_delivers_exact_then_relocated_exact_then_drifted_for_a_foreign_source(
    served_cli: _Cli,  # noqa: F811
    tmp_path: Path,
) -> None:
    """The whole §11.6 transcript, end to end, through argv against a served daemon.

    Unchanged span -> `exact`. Same span moved within its file -> still `exact`,
    with the *same* occurrence identity and a moved line overlay, because line
    movement alone may never break a verified match. Span edited -> `drifted`,
    carrying the complete §11.6.2 binding rather than an `exact` with a flag.
    """

    cruxible = served_cli
    _bootstrap(cruxible, tmp_path)
    claim_identity = _govern_a_foreign_span(cruxible, tmp_path)

    workspace = tmp_path / "workspace"
    (workspace / "corpus").mkdir(parents=True)
    working = workspace / FOREIGN_PATH
    working.write_bytes(FOREIGN_BYTES)

    # 1. The foreign file, unchanged: the governed span is verified against the
    #    accepted Claim and its logical source, not merely recognized by bytes.
    human, payload = _resolve_foreign(cruxible, workspace)

    assert payload["summary"]["exact"] == 1
    assert payload["summary"]["drifted"] == 0
    assert payload["summary"]["candidate"] == 0
    # Default served resolve is scoped (only_observed_sources=True); partial
    # health still proves freshness and admits `exact` while refusing false absence.
    assert payload["health"] == "partial"

    # The daemon fetched nothing, and the accepted law evidence says so: every
    # Capture behind this Claim is graded self-asserted, including the one that
    # names a logical source.
    explained = cruxible.json("get", claim_identity, "--detail", "why")["why"]
    assert {item["provenance_grade"] for item in explained["law_evidence"]["verdict_captures"]} == {
        "self-asserted"
    }

    exact = _card_for(payload, FOREIGN_SOURCE)
    assert exact["match_state"] == "exact"
    assert exact["match_basis"] is None
    assert exact["accepted_source"] == exact["observed_source"]
    assert exact["accepted_source"]["plane"] == "external"
    assert exact["accepted_source"]["identity"] == FOREIGN_IDENTITY
    assert exact["observed_commitment_digest"] == exact["expected_commitment_digest"]
    assert exact["grants_mutation_authority"] is False
    assert claim_identity.endswith(Path(exact["claim_addresses"][0]["artifact_path"]).stem)
    assert exact["at"] == payload["at"]
    # The overlay is where the bytes currently sit: line 3 of the original file.
    assert exact["line_overlay"]["start_line"] == 3
    assert human.strip().splitlines()[0].startswith(f"exact  {FOREIGN_PATH}:3-3  ")

    # 2. Relocate the same bytes inside the same file. Identity is
    #    (source, observed commitment, ordinal) and none of those moved, so the
    #    match survives and only the presentation overlay changes.
    working.write_bytes(GOVERNED_LINE + FOREIGN_PREAMBLE + FOREIGN_TRAILER)

    moved_human, moved = _resolve_foreign(cruxible, workspace)
    relocated = _card_for(moved, FOREIGN_SOURCE)

    assert moved["summary"]["exact"] == 1
    assert relocated["match_state"] == "exact"
    assert relocated["occurrence_identity_digest"] == exact["occurrence_identity_digest"]
    assert relocated["expected_commitment_digest"] == exact["expected_commitment_digest"]
    assert relocated["line_overlay"]["start_line"] == 1
    assert relocated["line_overlay"] != exact["line_overlay"]
    assert moved_human.strip().splitlines()[0].startswith(f"exact  {FOREIGN_PATH}:1-1  ")

    # 3. Edit the governed span itself. That is drift, and drift is its own
    #    state and its own card.
    edited_bytes = FOREIGN_BYTES.replace(b"accepted", b"rejected")
    working.write_bytes(edited_bytes)

    drift_human, drifted_payload = _resolve_foreign(cruxible, workspace)
    drifted = _card_for(drifted_payload, FOREIGN_SOURCE)

    assert drifted_payload["summary"] == {
        "tag": "playbill-coverage-batch-summary-v3",
        "exact": 0,
        "drifted": 1,
        "candidate": 0,
        "none": 0,
        "returned_spans": 1,
        "omitted_card_count": 0,
    }
    assert drifted["match_state"] == "drifted"
    # The full §11.6.2 tuple: accepted Claim and Capture, accepted coordinate,
    # expected commitment, newly observed commitment, the source identity on
    # both sides, and the bounded dependent count.
    assert drifted["claim_addresses"] == exact["claim_addresses"]
    assert drifted["capture_digests"] == exact["capture_digests"]
    assert drifted["at"] == drifted_payload["at"]
    assert drifted["expected_commitment_digest"] == exact["expected_commitment_digest"]
    assert drifted["observed_commitment_digest"] != drifted["expected_commitment_digest"]
    assert drifted["accepted_source"] == drifted["observed_source"] == exact["accepted_source"]
    assert drifted["dependent_claim_count"] == 1
    assert list(drifted["reason_codes"]) == ["commitment_superseded"]
    assert drifted["grants_mutation_authority"] is False

    drift_lines = drift_human.strip().splitlines()
    assert drift_lines[0].startswith(f"drifted  {FOREIGN_PATH}  ")
    assert drift_lines[0].endswith("[commitment_superseded]")
    assert drift_lines[-3] == (
        "Cruxible coverage: spans 0 exact, 1 drifted, 0 candidates, 0 none; "
        "cards 0 exact, 1 drifted, 0 candidates"
    )
    # The whole binding moved to the manifest view (and --json).
    manifest = cruxible.run(
        "coverage",
        "resolve",
        "--root",
        str(workspace),
        "--bind",
        f"{FOREIGN_PATH}={FOREIGN_SOURCE}",
        "--file",
        FOREIGN_PATH,
        "--view",
        "manifest",
    ).stdout
    binding = next(line for line in manifest.splitlines() if line.startswith("drifted  "))
    assert f"expected {drifted['expected_commitment_digest']}" in binding
    assert f"observed {drifted['observed_commitment_digest']}" in binding
    assert "dependents 1" in binding
    # The statement a card line leads with, read from the card's Claim address.
    from cruxible_core.coverage.contracts import CoverageResultV3
    from cruxible_core.runtime.playbill_manager import get_playbill_manager
    from cruxible_core.service.discovery.coverage import coverage_claim_lines

    (line,) = coverage_claim_lines(
        get_playbill_manager().get(drifted_payload["instance_id"]),
        CoverageResultV3.model_validate(drifted_payload),
    )
    assert claim_identity.endswith(line.claim)
    assert line.subject.startswith(f"{SUBJECT_KIND}/") and line.value is not None

    # 4. Nothing about accepted state moved across the whole transcript.
    assert drifted_payload["at"] == payload["at"] == moved["at"]


def test_cli_coverage_never_lets_identical_bytes_in_a_foreign_source_read_as_exact(
    served_cli: _Cli,  # noqa: F811
    tmp_path: Path,
) -> None:
    """The §11.6.1 cross-source law, now testable end to end.

    The same bytes sit in two working files. One is the logical source the
    accepted Capture cites; the other is not. Only the first is `exact`, and the
    second is a labeled `content_equivalent` candidate that inherits nothing --
    which is precisely why coverage is not keyed on `content digest -> Claims`.
    """

    cruxible = served_cli
    _bootstrap(cruxible, tmp_path)
    _govern_a_foreign_span(cruxible, tmp_path)

    workspace = tmp_path / "workspace"
    (workspace / "corpus").mkdir(parents=True)
    (workspace / FOREIGN_PATH).write_bytes(FOREIGN_BYTES)
    (workspace / COPY_PATH).write_bytes(FOREIGN_BYTES)

    _, payload = _resolve_foreign(
        cruxible,
        workspace,
        f"{FOREIGN_PATH}={FOREIGN_SOURCE}",
        f"{COPY_PATH}={COPY_SOURCE}",
    )

    assert payload["summary"]["exact"] == 1
    assert payload["summary"]["candidate"] == 1
    assert payload["summary"]["drifted"] == 0

    cited = _card_for(payload, FOREIGN_SOURCE)
    foreign = _card_for(payload, COPY_SOURCE)

    assert cited["match_state"] == "exact"
    assert foreign["match_state"] == "candidate"
    assert foreign["match_basis"] == "content_equivalent"
    assert list(foreign["reason_codes"]) == ["foreign_occurrence"]
    # Identical bytes, identical commitment -- and still a different answer,
    # because the accepted source and the observed source disagree.
    assert foreign["expected_commitment_digest"] == cited["expected_commitment_digest"]
    assert foreign["observed_source"]["identity"] == COPY_IDENTITY
    assert foreign["accepted_source"]["identity"] == FOREIGN_IDENTITY
    assert foreign["resolves_equivalence"] is False
    assert foreign["grants_mutation_authority"] is False


def test_cli_coverage_manifest_view_renders_the_boundary_over_the_catalogued_scope(
    served_cli: _Cli,  # noqa: F811
    tmp_path: Path,
) -> None:
    cruxible = served_cli
    _bootstrap(cruxible, tmp_path)
    _govern_the_bytes(cruxible, tmp_path)

    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / WORKING_PATH).write_bytes(GOVERNED_BYTES)
    (workspace / "notes.txt").write_bytes(b"ordinary working notes\n")

    # The file catalog binds both files; --view manifest renders the boundary.
    (workspace / ".cruxible").mkdir()
    (workspace / ".cruxible" / "files.yaml").write_text(
        "tag: playbill-source-catalog-v1\ncatalog_kind: portable\nentries:\n"
        f"  - name: {WORKING_SOURCE.removeprefix('external:')}\n    locator: {WORKING_PATH}\n"
        "  - name: workspace.notes\n    locator: notes.txt\n",
        encoding="utf-8",
    )
    status = cruxible.run(
        "coverage",
        "resolve",
        "--all",
        "--view",
        "manifest",
        "--root",
        str(workspace),
    ).stdout

    lines = status.strip().splitlines()
    assert lines[0] == "Cruxible coverage manifest: epoch 0, health partial, boundary incomplete"
    assert lines[1].startswith("instance ")
    assert "watcher absent, access profile cruxible.coverage.read" in lines
    assert "scope 2 source(s):" in lines
    assert "  external:workspace.handbook" in lines
    assert "  external:workspace.notes" in lines
    # Status renders the boundary, never the cards.
    assert not any(line.startswith(BATCH_SUMMARY_PREFIX) for line in lines)


def test_cli_coverage_refuses_a_working_path_it_was_never_given_a_binding_for(
    served_cli: _Cli,  # noqa: F811
    tmp_path: Path,
) -> None:
    cruxible = served_cli
    _bootstrap(cruxible, tmp_path)

    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / WORKING_PATH).write_bytes(GOVERNED_BYTES)
    (workspace / "copy.md").write_bytes(GOVERNED_BYTES)

    refused = CliRunner().invoke(
        cli,
        [
            "coverage",
            "resolve",
            "--root",
            str(workspace),
            "--bind",
            f"{WORKING_PATH}={WORKING_SOURCE}",
            "--file",
            "copy.md",
        ],
    )

    assert refused.exit_code != 0
    assert "no declared logical source binding" in refused.output
