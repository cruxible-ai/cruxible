"""``print()`` on an SDK result reads as the CLI prints it; ``repr()`` is its first line.

Before, ``print(cx.orient())`` was one ~2,000-character line, ``print(cx.coordinate)``
four digests, and ``print(intent)`` hid a refusal's diagnostics (findings F4, F5,
F9, F15). Each now renders through ``cruxible_client.contracts.text_display``,
which the CLI prints too.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from cruxible_client.authoring import sdk
from cruxible_client.contracts.authoring_landing import AuthoringLanded, AuthoringProposed
from cruxible_client.contracts.orient import OrientResult
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.text_display import (
    render_intent,
    render_orient,
    write_outcome_lines,
)
from cruxible_client.contracts.write import WriteOutcome

_OID = "0123456789ab" + "c" * 28
_COORDINATE = AcceptedCoordinate.model_validate(
    {
        "git_oid": _OID,
        "semantic_root": "sha256:" + "1" * 64,
        "generation_root": "sha256:" + "2" * 64,
        "compiler_digest": "sha256:" + "3" * 64,
    }
)


def test_a_coordinate_prints_as_its_short_git_oid_and_reprs_whole() -> None:
    assert str(_COORDINATE) == "0123456789ab"
    assert f"at {_COORDINATE}" == "at 0123456789ab"
    assert "semantic_root" in repr(_COORDINATE)


def test_an_orient_result_prints_the_cli_map() -> None:
    from cruxible_core.cli.commands.playbill import _render_orient

    result = OrientResult.model_validate(
        {
            "instance": "inst_demo",
            "generation": 3,
            "coordinate": _COORDINATE.model_dump(mode="json"),
            "proposed_at": "2026-11-14T00:00:00Z",
            "evaluation_time": "2026-11-14T00:00:00Z",
            "kinds": [{"kind": "shop.part", "subjects": 2, "fields": ["status"]}],
            "queries": [],
            "next": ['cx.orient(kind="shop.part")'],
        }
    )

    text = str(result)

    assert text == render_orient(result.model_dump(mode="json"))
    assert _render_orient is render_orient
    assert text.splitlines() == [
        "Cruxible inst_demo generation=3 at 0123456789ab proposed 2026-11-14T00:00:00Z",
        "Kinds (1):",
        "  shop.part  subjects=2  fields=status",
        "Next:",
        '  cx.orient(kind="shop.part")',
    ]
    # S1: a REPL echo is the CLI's first line, never a model dump.
    assert repr(result) == text.splitlines()[0]


def test_orient_renders_running_and_governance_pages_from_wire_fields() -> None:
    def page(section: str, **rows: object) -> str:
        return str(
            OrientResult.model_validate(
                {
                    "instance": "inst_demo",
                    "generation": 3,
                    "coordinate": _COORDINATE,
                    "proposed_at": "2026-11-14T00:00:00Z",
                    "evaluation_time": "2026-11-14T00:00:00Z",
                    "section": section,
                    **rows,
                }
            )
        )

    assert "(no runs in progress)" in page("running", runs=[])
    run = {
        "run": "Run:demo",
        "procedure": "Procedure:sync",
        "status": "running",
        "started_at": "2026-11-14T00:00:00Z",
        "nodes_done": 2,
    }
    running = page("running", runs=[run])
    assert "Run:demo" in running
    assert running == page("runs", runs=[run])
    principal = {"principal_id": "reviewer", "kind": "ordinary", "public_key": "a" * 64}
    text = page("principals", principals=[principal])
    assert "Principal:reviewer  ordinary  active  ed25519-v1" in text
    assert principal["public_key"] not in text
    policy = {
        "placement": "standalone",
        "policy_kind": "approval_policy",
        "declaring_artifact_identity": "ApprovalPolicy:instance",
        "declaring_artifact_kind": "ApprovalPolicy",
        "declaring_artifact_digest": "sha256:" + "a" * 64,
        "path": "approval-policy.json",
        "field_path": "$",
        "policy": {},
    }
    assert "ApprovalPolicy:instance  approval_policy  standalone  $" in page(
        "policies", policies=[policy]
    )
    runbook = {"runbook": "Runbook:sync", "lifecycle": "live", "steps": 2}
    assert "Runbook:sync  live  steps=2  triggers=0  last run=none" in page(
        "runbooks", runbooks=[runbook]
    )


def test_orient_runbooks_accept_explicit_null_last_run() -> None:
    # A wire client can supply null where the SDK omits the optional field.
    row: dict[str, object] = {
        "runbook": "Runbook:sync",
        "lifecycle": "live",
        "steps": 2,
        "triggers_total": 0,
        "last_run": None,
    }
    page = {
        "instance": "inst_demo",
        "generation": 3,
        "coordinate": _COORDINATE.model_dump(mode="json"),
        "proposed_at": "2026-11-14T00:00:00Z",
        "section": "runbooks",
        "runbooks": [row],
    }
    assert render_orient(page).endswith("last run=none")
    row["last_run_at"] = "2026-11-14T00:00:00Z"
    assert render_orient(page).endswith("last run=none at 2026-11-14T00:00:00Z")


def test_an_authoring_landing_prints_status_and_next() -> None:
    landed = AuthoringLanded(accepted_coordinate=_COORDINATE)
    proposed = AuthoringProposed(
        reason="accept_never", message="kept as a proposal (accept=never)", next="activate it"
    )

    assert str(landed) == "landed: accepted at 0123456789ab"
    assert str(proposed) == "kept as a proposal (accept=never)\nnext: activate it"
    assert repr(landed) == "landed: accepted at 0123456789ab"
    assert repr(proposed) == "kept as a proposal (accept=never)"
    assert landed.model_dump()["accepted_coordinate"]["git_oid"] == _OID


def test_a_write_outcome_prints_what_the_cli_prints() -> None:
    outcome = WriteOutcome.model_validate(
        {
            "status": "accepted",
            "coordinate": {"git_oid": _OID[:12], "generation": 4},
            "next": 'cx.get("shop.part/bp-1")',
        }
    )

    assert str(outcome).splitlines() == [
        f"accepted (generation 4, {_OID[:12]})",
        'next: cx.get("shop.part/bp-1")',
    ]
    assert str(outcome) == "\n".join(text for text, _err in write_outcome_lines(outcome))
    assert repr(outcome) == f"accepted (generation 4, {_OID[:12]})"
    assert repr([outcome]) == f"[accepted (generation 4, {_OID[:12]})]"


def test_a_refused_intent_prints_its_diagnostics() -> None:
    diagnostic = SimpleNamespace(
        code="cruxible.claim_type.string_unbounded",
        stage="law",
        offending_element="$.members[0]",
        message="the string field has no bound",
        repairs=(SimpleNamespace(description="use an enum"),),
        owner=None,
        disposition=None,
    )
    rendered = render_intent(
        intent_id="int-1",
        revision=2,
        state="refused",
        proposal_id=None,
        outcome=None,
        diagnostics=(diagnostic,),
    )

    assert rendered.splitlines() == [
        "intent int-1 revision 2: refused",
        "  cruxible.claim_type.string_unbounded at $.members[0]: the string field has no bound",
        "    repair: use an enum",
    ]


def test_vocabulary_results_print_what_the_cli_prints() -> None:
    """Walkthrough W20: print(cx.vocabulary.plan()) was a pydantic repr."""

    from cruxible_client.contracts.authoring_landing import AuthoringLanded
    from cruxible_client.contracts.vocabulary_file import (
        VocabularyApplyResult,
        VocabularyBaseline,
        VocabularyExportResult,
        VocabularyPlan,
        VocabularyPlanEntry,
        VocabularyPreflight,
    )

    baseline = VocabularyBaseline(
        git_oid=_OID,
        semantic_root=_COORDINATE.semantic_root,
        generation_root=_COORDINATE.generation_root,
        compiler_digest=_COORDINATE.compiler_digest,
        vocabulary_digest="sha256:" + "4" * 64,
    )
    plan = VocabularyPlan(
        path=".cruxible/vocabulary.yaml",
        based_on=baseline,
        entries=(
            VocabularyPlanEntry(
                definition="ClaimType:dev.item.title", action="retire", live_claims=2
            ),
            VocabularyPlanEntry(definition="ClaimType:dev.item.slug", action="not_in_file"),
        ),
        preflight=VocabularyPreflight(verdict="passed"),
    )
    assert str(plan).splitlines() == [
        "Vocabulary plan: .cruxible/vocabulary.yaml (based on 0123456789ab)",
        "Changes:",
        "  retire ClaimType:dev.item.title (2 live Claim(s) retire with it)",
        "Not in file (left as they are): 1",
        "  ClaimType:dev.item.slug",
        "Preflight: passed",
    ]
    applied = VocabularyApplyResult(
        status="landed",
        plan=plan,
        outcome=AuthoringLanded(accepted_coordinate=_COORDINATE),
        next="cruxible vocabulary export",
    )
    assert str(applied).splitlines()[-2:] == [
        "landed: accepted at 0123456789ab",
        "Next: cruxible vocabulary export",
    ]
    exported = VocabularyExportResult(
        path=".cruxible/vocabulary.yaml", status="written", based_on=baseline, kinds=2, fields=5
    )
    assert str(exported) == (
        "Wrote .cruxible/vocabulary.yaml (2 kind(s), 5 field(s)) at 0123456789ab"
    )
    for result in (plan, applied, exported):
        assert repr(result) == str(result).splitlines()[0]


def test_a_query_page_prints_the_cli_table() -> None:
    """Walkthrough W20: print(cx.query(...)) showed no rows."""

    from cruxible_client.authoring.compact_query import QueryResult, render_query_table
    from cruxible_client.contracts.compact_query import QueryResultRecord

    page = QueryResultRecord.model_validate(
        {
            "kind": "dev.item",
            "columns": [{"name": "state", "predicate": "dev.item.state", "type": "string"}],
            "rows": [{"subject": "dev.item/a", "state": "open"}],
            "receipt": {
                "mode": "inline",
                "spec_digest": "sha256:" + "5" * 64,
                "coordinate": _COORDINATE.model_dump(mode="json"),
                "evaluation_time": "2026-11-15T00:00:00Z",
            },
        }
    )
    result = QueryResult(page)
    assert str(result) == render_query_table(page)
    assert "dev.item/a" in str(result) and "open" in str(result)
    assert repr(result).startswith("<QueryResult rows=1")


def _health(state: str, **extra: object) -> dict[str, object]:
    return {"state": state, **extra}


def test_a_next_page_prints_what_cruxible_next_prints() -> None:
    """Walkthrough W20: print(cx.next()) was one 4 kB line of repr."""

    from cruxible_client import contracts as api
    from cruxible_client.contracts.text_display import next_lines

    status = api.NextStatus.model_validate(
        {
            "blocking": False,
            **{
                facet: _health("current")
                for facet in (
                    "instance",
                    "ledger_mirror",
                    "provider_lane",
                    "procedure_catalog",
                    "compiler",
                    "line_dispatch",
                    "consumers",
                    "triggers",
                )
            },
            "floor": _health(
                "stale",
                repair={
                    "operation": "cruxible.floor.export",
                    "target": "inst_demo",
                    "required_change": "replace_installed_floor",
                    "command": "cruxible floor export",
                },
            ),
        }
    )
    item = api.NextItem.model_validate(
        {
            "item_id": "sha256:" + "6" * 64,
            "severity": "repair",
            "reason": "claim_uncovered",
            "subject_identity": "Claim:CLM-" + "a" * 32,
            "related_identities": ["subjects/dev.item/a.json"],
            "detail": {"predicate": "dev.item.state"},
            "repair": {
                "operation": "cruxible.set",
                "target": "dev.item/a",
                "required_change": "restate_on_admitted_evidence",
                "command": 'cx.set("dev.item/a", "dev.item.state", "open", because="<TEXT>")',
                "operands_to_add": ["because"],
            },
        }
    )
    page = sdk.NextPage(
        coordinate=_COORDINATE,
        evaluation_time="2026-11-15T00:00:00Z",
        items=(item,),
        result_digest="sha256:" + "7" * 64,
        observed_domains=("accepted_state",),
        unobserved_domains=("workspace_floor",),
        status=status,
        unobserved=("workspace_floor",),
    )

    assert str(page).splitlines() == [
        "Status: floor stale  next=cruxible floor export",
        f"repair  claim_uncovered  Claim:CLM-{'a' * 32}  (dev.item/a dev.item.state)"
        "  next=cruxible.set",
        '  repair: cx.set("dev.item/a", "dev.item.state", "open", because="<TEXT>")',
        "  fill in: <TEXT> (why, in your words)",
        "Unobserved: workspace_floor",
    ]
    assert str(page) == "\n".join(
        next_lines(status=status, items=page.items, unobserved=page.unobserved)
    )
    assert repr(page) == "Status: floor stale  next=cruxible floor export"
    subject_only = item.model_copy(
        update={
            "related_identities": (),
            "detail": {"predicate": "dev.item.state", "subject": "subjects/dev.item/a.json"},
        }
    )
    assert "(dev.item/a dev.item.state)" in next_lines(status=status, items=[subject_only])[1]
    command = "cruxible line dispatch check --occurrence-id X --resolve --because <note>"
    pending = item.model_copy(
        update={"reason": "line_work_pending", "detail": {"repair_command": command}}
    )
    assert f"  command: {command}" in next_lines(status=status, items=[pending])
    assert command not in "\n".join(next_lines(status=status, items=[pending], brief=True))


def test_a_large_proposal_row_counts_its_slots_and_names_the_review() -> None:
    """Survey cold run: a 41-slot proposal row listed every slot inline."""

    from cruxible_client import contracts as api
    from cruxible_client.contracts.text_display import next_claim_about

    proposal = "sha256:" + "5" * 64

    def row(touches: list[str]) -> api.NextItem:
        return api.NextItem.model_validate(
            {
                "item_id": "sha256:" + "6" * 64,
                "severity": "repair",
                "reason": "proposal_awaiting_approval",
                "subject_identity": proposal,
                "detail": {"touches": touches},
                "repair": {
                    "operation": "cruxible.proposal.approve",
                    "target": proposal,
                    "required_change": "review_and_approve_the_candidate_with_your_signing_key",
                },
            }
        )

    slots = [f"dev.item/{name} dev.item.state" for name in "abcdefg"]
    assert next_claim_about(row(slots[:3])) == "; ".join(slots[:3])
    assert next_claim_about(row(slots)) == (
        "; ".join(slots[:3]) + f"; +4 more: cruxible proposal review {proposal}"
    )


def test_a_get_card_prints_what_cruxible_get_prints() -> None:
    """Walkthrough W20: print(cx.get(ref)) was a 1 kB repr."""

    from cruxible_client.contracts.get_reads import GetResult
    from cruxible_client.contracts.get_text import render_get

    result = GetResult.model_validate(
        {
            "ref": "SubjectKind:dev.item",
            "kind": "subject_kind",
            "detail": "summary",
            "coordinate": {"git_oid": _OID[:12], "generation": 3},
            "evaluation_time": "2026-11-15T00:00:00Z",
            "card": {
                "subject_kind": "SubjectKind:dev.item",
                "description": "An item.",
                "lifecycle": "live",
                "rule": "keys",
                "keys": ["dev.item.slug"],
                "uniqueness": "unique",
                "live_subjects": 1,
                "next": ["cruxible get SubjectKind:dev.item --detail history"],
            },
        }
    )
    card = sdk.KnowledgeCard(sdk.RefKind.SUBJECT_KIND, "dev.item", _COORDINATE, result.card, result)

    assert str(card) == render_get(result)
    assert str(card).splitlines() == [
        "subject_kind: SubjectKind:dev.item",
        "description: An item.",
        "lifecycle: live",
        "rule: keys",
        "keys: dev.item.slug",
        "uniqueness: unique",
        "live_subjects: 1",
        "next: cruxible get SubjectKind:dev.item --detail history",
    ]
    assert repr(card) == "subject_kind: SubjectKind:dev.item"


def _review_summary(**updates: object) -> object:
    from cruxible_client.contracts.proposal_summary import ProposalReviewSummary

    payload: dict[str, object] = {
        "proposal_id": "sha256:" + "a" * 64,
        "candidate_digest": "sha256:" + "b" * 64,
        "settlement_base": _COORDINATE.model_dump(mode="json"),
        "rationale": {"value": "Seen in the notes."},
        "counts": {"created": 3},
        "subject_kinds": {"line": {"created": 1}, "security.pair": {"created": 2}},
        "subject_kind_count": 2,
        "required_tier": "governed_write",
        "activation_policy": "snapshot",
        "approval_requirements": [],
        "findings": [],
        "finding_count": 0,
        "groups": [],
        "group_count": 2,
        **updates,
    }
    return ProposalReviewSummary.model_validate(payload)


def test_a_review_summary_prints_changes_and_definitions_not_json() -> None:
    """S6/S17: a proposal reads as the write that made it, plus one block per definition."""

    change = {
        "change": {
            "op": "set",
            "subject": "security.pair/p1",
            "field": "justification",
            "after": "not_in_execute_path",
            "claim": "CLM-" + "e" * 32,
            "verdict": "supported",
        },
        "role": "normative",
        "citations": [
            {
                "capture": "CAP-98cc912e1ba4",
                "origin": "self_source",
                "source": "doc-notes.md",
                "section": ["CVE-1"],
                "text": "## CVE-1\n\nNo caller reaches it.",
            },
            {
                "capture": "CAP-ef62b3dae254",
                "origin": "self_source",
                "source": "Principal:owner",
                "text": "Seen in the notes.",
            },
        ],
    }
    line = {
        "kind": "Line",
        "name": "security.kev-triage",
        "action": "created",
        "detail": {
            "kind": "line",
            "procedure": "security.kev-triage",
            "authority": "settle",
            "bindings": [
                {"slot": "fetch", "provider": "web/f3543a2990f6", "operation": "web.fetch"}
            ],
            "parameters": {"url": {"value": "https://example.test/kev.json"}},
            "acquisition": {"catalog.capture": ["https://example.test"]},
            "budgets": {"max_provider_calls": 1},
            "inbox": ["slot_contested"],
        },
    }
    mandate = {
        "kind": "ProcedureMandate",
        "name": "security.kev-triage-settle",
        "action": "revised",
        "detail": {
            "kind": "procedure-mandate",
            "line": "security.kev-triage",
            "grants": "settle",
            "valid_from": "2026-11-06T00:00:00Z",
            "expires_at": "2027-02-05T00:00:00Z",
            "namespace": ["claims"],
            "scope": [
                {
                    "claim_type": "ClaimType:security.vulnerability.kev_date_added",
                    "changes": {
                        "create": {"basis": ["extracted"]},
                        "retire": {"basis": ["absence"]},
                    },
                    "binds": "subject",
                }
            ],
        },
        "changed": [
            {
                "field": "expires_at",
                "before": {"value": "2027-01-01T00:00:00Z"},
                "after": {"value": "2027-02-05T00:00:00Z"},
            }
        ],
    }
    runbook = {
        "kind": "Runbook",
        "name": "security.maintain",
        "action": "created",
        "detail": {"kind": "runbook", "steps": ["Line:security.kev-triage", "action:x.y"]},
    }
    trigger = {
        "kind": "Trigger",
        "name": "security.daily",
        "action": "created",
        "detail": {
            "kind": "trigger",
            "schedule": "on cron 0 14 * * * (UTC)",
            "target": "Runbook:security.maintain",
        },
    }
    summary = _review_summary(
        changes=[change],
        change_count=2,
        changes_next=1,
        change_counts=[
            {"subject_kind": "security.pair", "field": "justification", "op": "set", "count": 2}
        ],
        definitions=[
            line,
            mandate,
            runbook,
            trigger,
            {"kind": "ClaimType", "name": "x.y", "action": "created"},
            {
                "kind": "CaptureContract",
                "name": "playbill.foreign-source.doc-notes.md",
                "action": "created",
            },
        ],
        definition_count=6,
    )
    text = str(summary)
    expected = [
        "Values (2; showing 1):",
        "  set security.pair/p1 justification: not_in_execute_path"
        f"  [CLM-{'e' * 32}; verdict supported; role normative]",
        "    cites CAP-98cc912e1ba4 doc-notes.md#CVE-1 (own words)",
        "      | ## CVE-1",
        "      | No caller reaches it.",
        "    cites CAP-ef62b3dae254 Principal:owner (own words): the Why text above",
        "More values: --changes-from 1",
        "Values by kind and field:",
        "  security.pair  justification  set  2",
        "Definitions (5):",
        "  Line security.kev-triage: created",
        "    binding      fetch -> web/f3543a2990f6#web.fetch",
        "    parameter    url = https://example.test/kev.json",
        "    acquisition  catalog.capture: https://example.test",
        "  ProcedureMandate security.kev-triage-settle: revised",
        "    valid      2026-11-06T00:00:00Z .. 2027-02-05T00:00:00Z",
        "    ClaimType                              create     revise  retire",
        "    security.vulnerability.kev_date_added  extracted  -       absence",
        "    changed expires_at: 2027-01-01T00:00:00Z -> 2027-02-05T00:00:00Z",
        "  Runbook security.maintain: created",
        "    1  Line:security.kev-triage",
        "    2  action:x.y",
        "    schedule  on cron 0 14 * * * (UTC)",
        "    target    Runbook:security.maintain",
        "  ClaimType x.y: created",
        # A file's own contract, created by its first citation, is listed apart
        # from the definitions a reviewer judges. Reserved stored names read in
        # their public spelling; the JSON keeps them.
        "Installed by a first file citation (1):",
        "  CaptureContract cruxible.foreign-source.doc-notes.md: created",
    ]
    lines = text.splitlines()
    for line_text in expected:
        assert line_text in lines, line_text
    assert lines.index("Installed by a first file citation (1):") > lines.index(
        "  ClaimType x.y: created"
    )
    assert '{"truncated"' not in text and '"value"' not in text
    assert "playbill." not in text
    assert summary.definitions[-1].name == "playbill.foreign-source.doc-notes.md"  # type: ignore[attr-defined]
    # The SDK's str() and the CLI print one renderer.
    from cruxible_client.contracts.text_display import render_review_summary

    assert text == render_review_summary(summary)  # type: ignore[arg-type]


def test_a_first_file_citation_contract_is_not_listed_as_a_judged_definition() -> None:
    """A value write citing a workspace file for the first time installs the file's
    own CaptureContract; the review lists it apart, not as a definition to judge."""

    summary = _review_summary(
        definitions=[
            {
                "kind": "CaptureContract",
                "name": "playbill.foreign-source.app.py",
                "action": "created",
            }
        ],
        definition_count=1,
    )
    lines = str(summary).splitlines()
    assert "Installed by a first file citation (1):" in lines
    assert "  CaptureContract cruxible.foreign-source.app.py: created" in lines
    assert not any(line.startswith("Definitions (") for line in lines)


def test_a_reviewed_proposal_prints_its_summary_without_a_request() -> None:
    from cruxible_client.authoring.approval import ReviewedProposal

    summary = _review_summary()
    reviewed = ReviewedProposal(
        SimpleNamespace(_display_file_paths=dict),  # type: ignore[arg-type]
        "inst",
        b"{}",
        summary.proposal_id,  # type: ignore[attr-defined]
        summary.candidate_digest,  # type: ignore[attr-defined]
        summary.model_dump_json().encode(),  # type: ignore[attr-defined]
    )
    assert str(reviewed) == str(summary)


# -- a file citation reads as the file's path, never only its catalog name ------------

_PATHS = {"doc-introduction-forms.py": "introduction/forms.py"}
_MOVED = {"doc-introduction-forms.py": "intro/forms.py"}


def _file_citation_review() -> object:
    return _review_summary(
        changes=[
            {
                "change": {
                    "op": "set",
                    "subject": "security.pair/p1",
                    "field": "justification",
                    "after": "not_in_execute_path",
                },
                "citations": [
                    {
                        "capture": "CAP-98cc912e1ba4",
                        "origin": "independent",
                        "source": "doc-introduction-forms.py",
                        "section": ["Forms"],
                        "text": "No caller reaches it.",
                    }
                ],
            }
        ],
        change_count=1,
    )


def test_a_review_cites_a_catalogued_file_by_its_current_path() -> None:
    from cruxible_client.contracts.text_display import render_review_summary

    summary = _file_citation_review()

    def cites(**kwargs: object) -> str:
        text = render_review_summary(summary, **kwargs)  # type: ignore[arg-type]
        (line,) = [item for item in text.splitlines() if item.startswith("    cites ")]
        return line

    assert cites(file_paths=_PATHS) == "    cites CAP-98cc912e1ba4 introduction/forms.py#Forms"
    # The file moved and its catalog entry followed: the new path.
    assert cites(file_paths=_MOVED) == "    cites CAP-98cc912e1ba4 intro/forms.py#Forms"
    # Nothing maps the name (no workspace, the entry removed): the stored name.
    assert cites() == "    cites CAP-98cc912e1ba4 doc-introduction-forms.py#Forms"
    assert cites(file_paths={}) == cites()
    # The JSON keeps the stored name.
    assert summary.changes[0].citations[0].source == "doc-introduction-forms.py"  # type: ignore[attr-defined]


def test_a_reviewed_proposal_reads_its_owners_workspace_catalog() -> None:
    from cruxible_client.authoring.approval import ReviewedProposal

    summary = _file_citation_review()
    reviewed = ReviewedProposal(
        SimpleNamespace(_display_file_paths=lambda: _PATHS),  # type: ignore[arg-type]
        "inst",
        b"{}",
        summary.proposal_id,  # type: ignore[attr-defined]
        summary.candidate_digest,  # type: ignore[attr-defined]
        summary.model_dump_json().encode(),  # type: ignore[attr-defined]
    )
    assert "cites CAP-98cc912e1ba4 introduction/forms.py#Forms" in str(reviewed)


def test_a_write_outcome_names_catalogued_and_noted_files_by_path() -> None:
    outcome = WriteOutcome.model_validate(
        {
            "status": "accepted",
            "coordinate": {"git_oid": _OID[:12], "generation": 4},
            "catalogued": [
                {
                    "file": "introduction/forms.py",
                    "name": "doc-introduction-forms.py",
                    "written": True,
                }
            ],
            "changes": [
                {
                    "op": "about",
                    "note": "NOTE-1",
                    "file": "doc-introduction-forms.py",
                    "section": ["Forms"],
                    "about": ["security.pair/p1"],
                }
            ],
        }
    )

    def lines(shown: WriteOutcome) -> list[str]:
        return str(shown).splitlines()[1:]

    # The path first; the catalog name only as a detail.
    assert lines(outcome.with_file_paths(_PATHS)) == [
        "  catalogued introduction/forms.py (as doc-introduction-forms.py)",
        "  note introduction/forms.py#Forms about security.pair/p1  [NOTE-1]",
    ]
    assert lines(outcome.with_file_paths(_MOVED))[1].startswith("  note intro/forms.py#Forms")
    # No catalog was read (a write that names no file by its catalog name): the name.
    assert lines(outcome)[1].startswith("  note doc-introduction-forms.py#Forms")
    # Display only: the fields and the JSON are unchanged.
    shown = outcome.with_file_paths(_PATHS)
    assert shown.model_dump(mode="json") == outcome.model_dump(mode="json")
    assert outcome.file_paths is None and shown.file_paths == _PATHS


def test_a_get_card_names_evidence_and_backlinked_files_by_path() -> None:
    from cruxible_client.contracts.get_reads import (
        Backlink,
        GetBacklinks,
        GetCaptureEvidence,
        GetEvidence,
        GetResult,
    )
    from cruxible_client.contracts.get_text import render_get

    capture = GetCaptureEvidence(
        capture="CAP-0123456789ab",
        contract="CaptureContract:playbill.foreign-source.doc-introduction-forms.py",
        version=1,
        source="doc-introduction-forms.py",
        observed_at=datetime(2026, 11, 15, tzinfo=UTC),
        role="copy",
        origin="independent",
        status="admitted",
    )
    coordinate = {"git_oid": _OID[:12], "generation": 4}
    when = "2026-11-15T00:00:00Z"
    evidence = GetResult.model_validate(
        {
            "ref": "CLM-1",
            "kind": "claim",
            "detail": "evidence",
            "coordinate": coordinate,
            "evaluation_time": when,
            "evidence": GetEvidence(value="x", captures=(capture,), attestations=()).model_dump(
                mode="json"
            ),
        }
    )
    backlinks = GetResult.model_validate(
        {
            "ref": "security.pair/p1",
            "kind": "subject",
            "detail": "backlinks",
            "coordinate": coordinate,
            "evaluation_time": when,
            "backlinks": GetBacklinks(
                target="security.pair/p1",
                links=(
                    Backlink(
                        relation="cites",
                        source_kind="Claim",
                        source="CLM-1",
                        file="doc-introduction-forms.py",
                        section=("Forms",),
                    ),
                ),
            ).model_dump(mode="json"),
        }
    )

    def capture_line(**kwargs: object) -> str:
        text = render_get(evidence, **kwargs)  # type: ignore[arg-type]
        assert text is not None
        return text.splitlines()[1]

    shown = capture_line(file_paths=_PATHS)
    assert "source=introduction/forms.py" in shown
    assert shown.endswith("location in introduction/forms.py: admitted")
    assert "citation=" not in shown
    assert "source=intro/forms.py" in capture_line(file_paths=_MOVED)
    assert "source=doc-introduction-forms.py" in capture_line()
    with_citation = GetResult.model_validate(
        {
            "ref": "CLM-1",
            "kind": "claim",
            "detail": "evidence",
            "coordinate": coordinate,
            "evaluation_time": when,
            "evidence": GetEvidence(
                value="x",
                captures=(capture.model_copy(update={"citation_id": "sha256:" + "ab" * 32}),),
                attestations=(),
            ).model_dump(mode="json"),
        }
    )
    rendered_cit = render_get(with_citation, file_paths=_PATHS)
    assert rendered_cit is not None
    assert "capture CAP-0123456789ab  citation=abababababab  " in rendered_cit
    linked = render_get(backlinks, file_paths=_PATHS)
    assert linked == "cites Claim CLM-1 introduction/forms.py#Forms"
    assert render_get(backlinks) == "cites Claim CLM-1 doc-introduction-forms.py#Forms"

    # The SDK card read the catalog with the answer; str() reads nothing.
    card = sdk.KnowledgeCard(
        sdk.RefKind.CLAIM, "CLM-1", _COORDINATE, evidence.evidence, evidence, _PATHS
    )
    assert "source=introduction/forms.py" in str(card)


def test_catalog_file_paths_maps_names_to_current_paths_and_never_raises(
    tmp_path: Path,
) -> None:
    from cruxible_client.authoring.files import catalog_file, remove_catalog_entry
    from cruxible_client.authoring.selectors import catalog_file_paths

    (tmp_path / "introduction").mkdir()
    (tmp_path / "introduction" / "forms.py").write_text("x\n")
    assert dict(catalog_file_paths(None)) == {}
    assert dict(catalog_file_paths(tmp_path)) == {}  # no catalog yet
    catalog_file(tmp_path, path=tmp_path / "introduction" / "forms.py")
    assert dict(catalog_file_paths(tmp_path)) == _PATHS
    # The file moves and the entry follows it under the same name.
    (tmp_path / "intro").mkdir()
    (tmp_path / "introduction" / "forms.py").rename(tmp_path / "intro" / "forms.py")
    catalog_file(
        tmp_path, name="doc-introduction-forms.py", path=tmp_path / "intro/forms.py", replace=True
    )
    assert dict(catalog_file_paths(tmp_path)) == _MOVED
    remove_catalog_entry(tmp_path, name="doc-introduction-forms.py")
    assert dict(catalog_file_paths(tmp_path)) == {}
    # An unreadable catalog maps nothing rather than failing the read.
    (tmp_path / ".cruxible" / "files.yaml").write_text("entries: [")
    assert dict(catalog_file_paths(tmp_path)) == {}


def test_a_get_card_body_prints_reserved_names_in_their_public_spelling() -> None:
    """A card prints one spelling in its body and its next: lines; JSON keeps the stored id."""

    from cruxible_client.contracts.get_reads import GetResult
    from cruxible_client.contracts.get_text import render_get

    stored = "CaptureContract:playbill.coordinator-self-source-v1"
    result = GetResult.model_validate(
        {
            "ref": stored,
            "kind": "capture_contract",
            "detail": "summary",
            "coordinate": {"git_oid": _OID[:12], "generation": 3},
            "evaluation_time": "2026-11-15T00:00:00Z",
            "card": {
                "contract": stored,
                "version": 1,
                "lifecycle": "live",
                "captures": {"latest": "playbill.foreign-source.doc-notes.md"},
                "admitted_by": ["ClaimType:dev.item.status", stored],
                "next": ["cruxible get CaptureContract:cruxible.coordinator-self-source-v1"],
            },
        }
    )

    text = render_get(result)
    assert text is not None
    assert "contract: CaptureContract:cruxible.coordinator-self-source-v1" in text.splitlines()
    assert "captures: latest=cruxible.foreign-source.doc-notes.md" in text.splitlines()
    assert (
        "admitted_by: ClaimType:dev.item.status, "
        "CaptureContract:cruxible.coordinator-self-source-v1"
    ) in text.splitlines()
    assert "playbill." not in text
    assert result.model_dump(mode="json")["card"]["contract"] == stored


def test_a_review_prints_a_multi_line_why_as_lines_not_escapes() -> None:
    """A Procedure's rationale reads as its paragraphs, never a literal \\n."""

    summary = _review_summary(
        rationale={"value": "Settled from the KEV feed.\n\nTwo rows changed.\x1b[2J\n"}
    )
    lines = str(summary).splitlines()
    start = lines.index("Why: Settled from the KEV feed.")
    # Line breaks kept and indented; control characters still escaped.
    assert lines[start + 1 : start + 3] == ["", "  Two rows changed.\\x1b[2J"]
    assert "\\n" not in str(summary)
    cut = _review_summary(rationale={"value": "One.\nTwo", "truncated": True})
    assert "  Two..." in str(cut).splitlines()
    assert "Why: Seen in the notes." in str(_review_summary()).splitlines()


def test_a_run_card_prints_counts_and_one_line_per_terminal_not_every_outcome() -> None:
    """coldcli-06: `get RUN-...` printed 120-380 KB of outcomes; its proof keeps them."""

    from cruxible_client.contracts.get_reads import GetResult
    from cruxible_client.contracts.get_text import render_get

    outcomes = [
        {"sequence": index + 1, "event_kind": kind, "payload_digest": "sha256:" + "a" * 64}
        for index, kind in enumerate(["claim_written"] * 180 + ["capture_landed"])
    ]
    result = GetResult.model_validate(
        {
            "ref": "ProcedureRun:RUN-1",
            "kind": "procedure_run",
            "detail": "summary",
            "coordinate": {"git_oid": _OID[:12], "generation": 3},
            "evaluation_time": "2026-11-15T00:00:00Z",
            "card": {
                "run": "RUN-1",
                "procedure": "Procedure:security.osv-query",
                "status": "succeeded",
                "nodes_done": 2,
                "nodes_total": 2,
                "started_at": "2026-11-15T00:00:00Z",
                "nodes": [
                    {"node": "affected", "kind": "extract", "verdict": "succeeded", "sequence": 3}
                ],
                "result": {"rows": ["r" * 50] * 40},
                "outcomes": outcomes,
                "terminal_egress": [
                    {
                        "node_id": "write",
                        "kind": "claims",
                        "verdict": "delivered",
                        "required_authority": "settle",
                        "settle_outcome": "settled",
                        "accepted_git_oid": "b" * 40,
                        "proposal_id": "sha256:" + "c" * 64,
                        "candidate_digest": "sha256:" + "d" * 64,
                    }
                ],
                "next": ["cruxible get ProcedureRun:RUN-1 --detail proof"],
            },
        }
    )
    text = render_get(result)
    assert text is not None
    assert "outcomes: 181 (capture_landed 1, claim_written 180)" in text.splitlines()
    assert "terminals:" in text and "  write  claims  delivered  settled bbbbbbbbbbbb" in text
    assert "payload_digest" not in text and "sha256:" + "a" * 64 not in text
    result_line = next(line for line in text.splitlines() if line.startswith("result: "))
    assert len(result_line) < 260
    assert text.splitlines()[-1] == "next: cruxible get ProcedureRun:RUN-1 --detail proof"


def test_sdk_results_print_short_text_not_a_model_dump() -> None:
    """coldsdk-03: whoami, kits, proposals and receipts printed a raw repr."""

    from cruxible_client.contracts import ApprovalReceipt, ProposalList, WhoAmI
    from cruxible_client.contracts.kits import InstalledKit, KitStatus

    coordinate = _COORDINATE.model_dump(mode="json")
    whoami = WhoAmI.model_validate(
        {
            "actor_id": "owner",
            "credential_label": None,
            "actor_id_source": "principal_claim",
            "authenticated": False,
            "credential_permission_mode": "admin",
            "principal_registration_status": "active",
            "active_principal_ids": ["owner", "reviewer"],
            "coordinate": coordinate,
            "can_author": True,
            "authoring_refusal": None,
        }
    )
    assert repr(whoami) == "actor: owner (principal setting; unauthenticated)"
    assert str(whoami).splitlines()[1:] == [
        "mode: admin; principal active; principals owner, reviewer",
        "can author: yes",
        "coordinate: 0123456789ab",
    ]

    kits = KitStatus(kits=(InstalledKit(kit_id="security", version="1.3.0", content_digest="d"),))
    assert repr(kits) == "kits: security 1.3.0"
    assert repr(KitStatus()) == "No kits installed."

    page = ProposalList.model_validate({"coordinate": coordinate, "entries": []})
    assert repr(page) == "0 proposals"
    assert str(page).splitlines()[-1] == f"Coordinate: {_OID}"

    # sec N5: the reviewer's key signed; the owner's connection sent it and activated.
    receipt = ApprovalReceipt.model_validate(
        {
            "proposal_id": "sha256:" + "1" * 64,
            "candidate_digest": "sha256:" + "2" * 64,
            "signer_id": "reviewer",
            "submitted_by": "owner",
            "signing_semantic_root": "sha256:" + "3" * 64,
            "attestation_digest": "sha256:" + "4" * 64,
            "key_history_ref": "principals/reviewer.json@sha256:" + "3" * 64,
            "activation": {
                "proposal_id": "sha256:" + "1" * 64,
                "activated_by": "owner",
                "status": "accepted",
                "accepted_coordinate": coordinate,
                "workspace_advertisement": {"status": "not_attached", "workspace_path": None},
            },
        }
    )
    assert repr(receipt) == f"approved sha256:{'1' * 64} by reviewer (sent by owner)"
    assert str(receipt).splitlines()[1] == (
        f"activated sha256:{'1' * 64} by owner: accepted at 0123456789ab"
    )
    assert "tag=" not in str(receipt) + repr(receipt)


def test_a_query_card_prints_its_clauses_by_their_authored_names() -> None:
    """sec N11 / psw F8: the card was a cut repr (`from_=`, `params_contract=none`)."""

    from cruxible_client.contracts.get_reads import GetResult
    from cruxible_client.contracts.get_text import render_get

    result = GetResult.model_validate(
        {
            "ref": "query:sec.old",
            "kind": "query",
            "detail": "summary",
            "coordinate": {"git_oid": _OID[:12], "generation": 3},
            "evaluation_time": "2026-11-15T00:00:00Z",
            "card": {
                "query": "sec.old",
                "definition": {
                    "query": "sec.old",
                    "description": "Judgments older than three days.",
                    "from": {"e": "security.app_exposure"},
                    "where": "e.judged_at < now - 3d",
                    "fields": ["e.verdict", {"name": "e.justification"}],
                },
                "description": "Judgments older than three days.",
                "next": ["cruxible get query:sec.old --detail proof"],
            },
        }
    )
    text = render_get(result)
    assert text is not None
    assert text.splitlines() == [
        "query: sec.old",
        "from: e=security.app_exposure",
        "where: e.judged_at < now - 3d",
        'fields: e.verdict, {"name":"e.justification"}',
        "description: Judgments older than three days.",
        "next: cruxible get query:sec.old --detail proof",
    ]


def test_a_printed_proposal_page_names_its_next_page_on_each_client() -> None:
    """Review F-002: print(cx.proposals(limit=1)) never said the page was partial."""

    from cruxible_client.contracts import ProposalList
    from cruxible_client.contracts.text_display import proposal_list_lines

    page = ProposalList.model_validate(
        {
            "coordinate": _COORDINATE.model_dump(mode="json"),
            "status_filter": "open",
            "entries": [
                {
                    "proposal_id": "sha256:" + "1" * 64,
                    "actor_id": "owner",
                    "target_ref": None,
                    "admitted_at": None,
                    "verdict": "candidate",
                    "status": "open",
                }
            ],
            "truncated": True,
            "next_cursor": "NEXT-PAGE",
        }
    )
    printed = str(page).splitlines()
    # The CLI prints the same rows, then its own `Truncated. Next: --cursor NEXT-PAGE`.
    assert printed[:-1] == proposal_list_lines(page)
    assert printed[-1] == "Truncated. Next: cx.proposals(status='open', cursor='NEXT-PAGE')"
    assert repr(page) == "1 proposal (open 1); more: next_cursor"


def test_large_accepted_write_outcome_renders_compact_change_lines() -> None:
    """Large accepted bulk writes omit per-change value prose in ``str()``."""

    from cruxible_client.contracts.write import ChangeOutcome

    before_prose = "Before rationale prose " + ("x" * 230)
    after_prose = "After rationale prose " + ("y" * 230)
    changes: list[ChangeOutcome] = [
        ChangeOutcome(op="create", subject="sec.finding/fnd-new", resolved="created"),
        ChangeOutcome(
            op="add",
            subject="sec.finding/fnd-000",
            field="tags",
            after=after_prose,
            claim=f"CLM-{800:032x}",
            verdict="supported",
        ),
        ChangeOutcome(
            op="retire",
            subject="sec.finding/fnd-000",
            field="old_note",
            before=before_prose,
            claim=f"CLM-{801:032x}",
        ),
        ChangeOutcome(
            op="rebind",
            subject="sec.finding/fnd-000",
            field="rationale",
            after=after_prose,
            claim=f"CLM-{802:032x}",
            verdict="supported",
        ),
        ChangeOutcome(
            op="set",
            subject="sec.finding/fnd-000",
            field="summary",
            before=after_prose,
            after=after_prose,
            claim=f"CLM-{803:032x}",
            verdict="supported",
        ),
    ]
    for index in range(80):
        verdict = "uncovered" if index == 1 else "supported"
        already_live = index == 2
        retired = (f"CLM-{(index + 500):032x}",) if index == 3 else ()
        contenders = (f"CLM-{(index + 900):032x}",) if index == 4 else ()
        changes.append(
            ChangeOutcome(
                op="set",
                subject=f"sec.finding/fnd-{index:03d}",
                field="rationale",
                before=before_prose,
                after=after_prose,
                claim=f"CLM-{index:032x}",
                verdict=verdict,
                already_live=already_live,
                retired=retired,
                contenders_created=contenders,
                capture="CAP-0123456789ab",
                role="normative",
                based_on=(f"CLM-{(index + 1000):032x}",),
            )
        )
    outcome = WriteOutcome.model_validate(
        {
            "status": "accepted",
            "changes": [item.model_dump(mode="json") for item in changes],
            "catalogued": [{"file": "notes.md", "name": "doc-notes.md", "written": True}],
            "docs": [
                {
                    "file": "notes.md",
                    "section": ["Decision"],
                    "after_digest": "sha256:" + "a" * 64,
                    "written": True,
                }
            ],
            "hint": "Reviewed in bulk.",
            "blast_radius": {
                "roots": [
                    {
                        "claim": f"CLM-{0:032x}",
                        "subject": "sec.finding/fnd-000",
                        "field": "rationale",
                        "predicate": "sec.finding.rationale",
                        "trigger": "revised",
                    }
                ],
                "dependents": [
                    {
                        "claim": "CLM-" + "f" * 32,
                        "subject": "sec.report/r-1",
                        "field": "summary",
                        "predicate": "sec.report.summary",
                        "role": "normative",
                        "depth": 1,
                        "via": f"CLM-{0:032x}",
                        "root": f"CLM-{0:032x}",
                        "edge_kind": "based_on",
                    }
                ],
                "direct_count": 1,
                "transitive_count": 0,
                "affected_subjects": ["sec.report/r-1"],
                "affected_subject_count": 1,
                "max_depth_reached": 1,
                "truncated": False,
            },
            "warnings": [
                {
                    "code": "cruxible.write.verdict_not_supported",
                    "change": 1,
                    "claim": f"CLM-{1:032x}",
                    "verdict": "uncovered",
                    "message": "Evidence not admitted.",
                }
            ],
            "coordinate": {"git_oid": _OID[:12], "generation": 42},
            "next": 'cx.get("sec.finding/fnd-000")',
        }
    )

    rendered = str(outcome)
    assert len(rendered.encode("utf-8")) <= 8192
    assert before_prose not in rendered
    assert after_prose not in rendered
    assert "verdict supported" not in rendered
    assert "evidence CAP-0123456789ab" not in rendered
    assert "role normative" not in rendered
    assert "based on CLM-" not in rendered

    lines = rendered.splitlines()
    assert lines[0] == f"accepted (generation 42, {_OID[:12]})"
    assert "Reviewed in bulk." in lines
    assert "  catalogued notes.md (as doc-notes.md)" in lines
    assert f"  doc notes.md ['Decision']: written (sha256:{'a' * 64})" in lines
    assert "  create sec.finding/fnd-new: created" in lines
    assert f"  add sec.finding/fnd-000 tags [CLM-{800:032x}]" in lines
    assert f"  retire sec.finding/fnd-000 old_note [CLM-{801:032x}]" in lines
    assert f"  rebind sec.finding/fnd-000 rationale [CLM-{802:032x}]" in lines
    assert f"  reobserve sec.finding/fnd-000 summary [CLM-{803:032x}]" in lines
    assert f"  set sec.finding/fnd-000 rationale [CLM-{0:032x}]" in lines
    assert f"  set sec.finding/fnd-001 rationale [CLM-{1:032x}; verdict uncovered]" in lines
    assert f"  set sec.finding/fnd-002 rationale [CLM-{2:032x}; already live]" in lines
    assert (
        f"  set sec.finding/fnd-003 rationale [CLM-{3:032x}; also retires CLM-{503:032x}]" in lines
    )
    assert (
        f"  set sec.finding/fnd-004 rationale [CLM-{4:032x}; contends with CLM-{904:032x}]" in lines
    )
    assert "warning cruxible.write.verdict_not_supported: Evidence not admitted." in lines
    assert any("blast radius:" in line for line in lines)
    assert lines[-1] == 'next: cx.get("sec.finding/fnd-000")'
    assert rendered == "\n".join(text for text, _err in write_outcome_lines(outcome))


def test_small_accepted_and_non_accepted_writes_keep_before_after_prose() -> None:
    """Small accepted writes (<= 10 changes) and non-accepted writes keep full values."""

    from cruxible_client.contracts.write import ChangeOutcome

    before_prose = "Prior detailed rationale text."
    after_prose = "Updated detailed rationale text."
    small_changes = tuple(
        ChangeOutcome(
            op="set",
            subject=f"sec.finding/fnd-{index:02d}",
            field="rationale",
            before=before_prose,
            after=after_prose,
            claim=f"CLM-{index:032x}",
            verdict="supported",
        )
        for index in range(10)
    )
    small_accepted = WriteOutcome(
        status="accepted",
        changes=small_changes,
        coordinate={"git_oid": _OID[:12], "generation": 5},
    )
    small_text = str(small_accepted)
    assert f"{before_prose} -> {after_prose}" in small_text
    assert "verdict supported" in small_text

    large_changes = tuple(
        ChangeOutcome(
            op="set",
            subject=f"sec.finding/fnd-{index:02d}",
            field="rationale",
            before=before_prose,
            after=after_prose,
            claim=f"CLM-{index:032x}",
            verdict="supported",
        )
        for index in range(12)
    )
    for status in ("would_accept", "would_await_approval", "awaiting_approval", "refused"):
        non_accepted = WriteOutcome(
            status=status,  # type: ignore[arg-type]
            changes=large_changes,
            coordinate={"git_oid": _OID[:12], "generation": 5},
        )
        non_accepted_text = str(non_accepted)
        assert f"{before_prose} -> {after_prose}" in non_accepted_text
        assert "verdict supported" in non_accepted_text
