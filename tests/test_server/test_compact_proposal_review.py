"""D4 compact ``cruxible proposal review --json`` tests on a 25-Claim / 47-dependent succession."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, ClassVar, Literal

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, CruxibleClient, Field, Subject
from cruxible_client.advanced import FileEvidence
from cruxible_client.contracts.artifacts import ArtifactLifecycle
from cruxible_client.contracts.authoring.inputs import ClaimTypeSuccessionInput
from cruxible_client.contracts.claim_handles import CLAIM_FULL_RE, short_claim_id
from cruxible_client.contracts.claim_types import claim_type_digest
from cruxible_client.contracts.claims import ClaimType
from cruxible_client.contracts.proposal_summary import ProposalReviewSummary
from cruxible_client.contracts.shapes import EnumType
from cruxible_core.cli.main import cli


class _DemoItem(Subject):
    """Tracked item."""

    kind: ClassVar[str] = "demo.item"
    slug: Annotated[str, Field(key=True, min_len=1, max_len=64)]
    status: Annotated[Literal["draft", "active"], Field(description="Current status.")]
    summary: Annotated[str | None, Field(min_len=1, max_len=200)] = None
    notes: Annotated[str | None, Field(min_len=1, max_len=200)] = None


def test_compact_proposal_review_json_on_25_claim_47_dependent_succession(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify compact ``proposal review --json`` trims bulky lists while preserving governance.

    Exercises a 25-Claim / 47-dependent ClaimType succession:
    - Default ``proposal review --json`` is compact (no ``groups``, no ``changes`` page,
      counts-only ``blast_radius``), stays a valid ``ProposalReviewSummary``, keeps exact
      counts/definitions/candidate_digest/governance, and cuts serialized bytes dramatically.
    - Explicit expansion flags (``--include-changes``, ``--changes-from 0``,
      ``--include-groups``, ``--include-blast-radius``, ``--expand all``) restore each section.
    - HTTP default (``client.review_proposal``) stays backward-compatible, ``--detail --json``
      still returns the full ``ProposalReview``, and candidate-bound approval succeeds.
    """
    from cruxible_core.governance.keys import generate_client_principal_key
    from cruxible_core.runtime.permissions import reset_permissions
    from cruxible_core.runtime.playbill_manager import get_playbill_manager
    from cruxible_core.server.app import create_app
    from cruxible_core.server.credentials import reset_runtime_credential_store
    from cruxible_core.server.registry import get_registry, reset_registry

    state = tmp_path / "state"
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state))
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    monkeypatch.delenv("CRUXIBLE_JSON_COMPACT", raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()

    registered = get_registry().create_governed_instance_with_id("inst_compact_review")
    instance_id = registered.record.instance_id
    managed = Path(registered.record.location)

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "spec.md").write_text(
        "# Spec\n\n## Details\n"
        + ("Evidence sentence describing item triage status and review rules. " * 6)
        + "\n",
        encoding="utf-8",
    )

    owner = generate_client_principal_key(
        tmp_path / "owner-custody",
        principal_id="operator",
        kind="ordinary",
        forbidden_roots=(managed,),
    )
    reviewer = generate_client_principal_key(
        tmp_path / "reviewer-custody",
        principal_id="reviewer",
        kind="ordinary",
        forbidden_roots=(managed,),
    )

    try:
        with TestClient(create_app()) as http:
            init_resp = http.post(
                f"/api/v1/{instance_id}/init",
                json={
                    "principals": [
                        owner.principal.model_dump(mode="json"),
                        reviewer.principal.model_dump(mode="json"),
                    ],
                },
            )
            assert init_resp.status_code == 200, init_resp.text

            transport = CruxibleClient(base_url="http://cruxible")
            transport._client = http  # type: ignore[assignment]
            cx = Cruxible._from_client(transport, instance_id=instance_id, workspace=workspace)

            # Seed vocabulary and 25 root Claims with 47 downstream based_on dependents.
            with cx.tx(because="Seed demo.item vocabulary.") as seed_tx:
                seed_tx.schema(_DemoItem)
            assert seed_tx.receipt is not None and seed_tx.receipt.status == "accepted"
            cx.refresh()

            with cx.tx(because="Create 25 items with initial status.") as batch_tx:
                for i in range(25):
                    batch_tx.put_raw(
                        "demo.item",
                        f"item-{i:02d}",
                        status="draft",
                        cite=FileEvidence(file="spec.md#Details"),
                    )
            assert batch_tx.receipt is not None and batch_tx.receipt.status == "accepted"
            assert batch_tx.receipt.outcome is not None
            status_claims = [
                c.claim for c in batch_tx.receipt.outcome.changes if c.field == "status"
            ]
            assert len(status_claims) == 25
            cx.refresh()

            with cx.tx(because="Create 47 dependent Claims.") as dep_tx:
                dep_count = 0
                for i in range(25):
                    if dep_count < 47:
                        dep_tx.update_raw(
                            "demo.item",
                            f"item-{i:02d}",
                            summary=f"Summary derived from item-{i:02d} status",
                            based_on=[status_claims[i]],
                            cite=FileEvidence(file="spec.md#Details"),
                        )
                        dep_count += 1
                    if dep_count < 47:
                        dep_tx.update_raw(
                            "demo.item",
                            f"item-{i:02d}",
                            notes=f"Secondary note derived from item-{i:02d} status",
                            based_on=[status_claims[i]],
                            cite=FileEvidence(file="spec.md#Details"),
                        )
                        dep_count += 1
            assert dep_tx.receipt is not None and dep_tx.receipt.status == "accepted"
            cx.refresh()

            # Propose ClaimType succession carrying all 25 Claims (kept pending for review).
            proof = cx.get("ClaimType:demo.item.status", detail="proof").value
            assert isinstance(proof, dict)
            current_ct = ClaimType.model_validate(proof["envelope"])
            successor_ct = current_ct.model_copy(
                update={
                    "value": current_ct.value.model_copy(
                        update={"type": EnumType(members=("draft", "active", "archived"))}
                    ),
                    "lifecycle": ArtifactLifecycle(
                        predecessor_digest=claim_type_digest(current_ct).tagged
                    ),
                }
            )
            with cx.tx(
                because="Add archived state to demo.item.status.",
                accept="never",
            ) as succ_tx:
                succ_tx.add_definitions(
                    ClaimTypeSuccessionInput(
                        kind="claim_type_succession",
                        successor=successor_ct,
                        carry_all=True,
                    )
                )
            assert succ_tx.receipt is not None and succ_tx.receipt.proposal_id is not None
            proposal_id = succ_tx.receipt.proposal_id

            monkeypatch.setattr(
                "cruxible_core.cli.commands._common._get_client",
                lambda: transport,
            )

            def _run_cli(*extra: str) -> str:
                res = CliRunner().invoke(
                    cli,
                    [
                        "--server-url",
                        "http://cruxible",
                        "--instance-id",
                        instance_id,
                        "proposal",
                        "review",
                        proposal_id,
                        "--workspace-root",
                        str(workspace),
                        *extra,
                    ],
                )
                assert res.exit_code == 0, res.output
                return res.output

            # 1. Default `--json` is compact and stays a valid ProposalReviewSummary.
            compact_out = _run_cli("--json")
            compact_bytes = len(compact_out.encode("utf-8"))
            compact_data = json.loads(compact_out)
            compact_model = ProposalReviewSummary.model_validate(compact_data)

            assert compact_model.proposal_id == proposal_id
            assert compact_model.candidate_digest.startswith("sha256:")
            assert compact_model.counts.created == 0
            assert compact_model.counts.revised == 26
            assert compact_model.counts.retired == 0
            assert compact_model.change_count == 25
            assert compact_model.changes == ()
            assert compact_model.changes_next == 0
            assert compact_model.change_counts
            assert compact_model.definition_count == 1
            assert len(compact_model.definitions) == 1
            assert compact_model.group_count == 2
            assert compact_model.groups == ()
            assert compact_model.required_tier == "governed_write"
            assert compact_model.activation_policy == "snapshot"
            assert compact_model.blast_radius is not None
            assert compact_model.blast_radius.direct_count == 47
            assert compact_model.blast_radius.affected_subject_count == 24
            assert compact_model.blast_radius.roots == ()
            assert compact_model.blast_radius.dependents == ()
            assert compact_model.blast_radius.affected_subjects == ()
            # Even str() on the compacted summary surfaces the blast-radius count line.
            assert "47 downstream Claims across 24 Subjects" in str(compact_model)

            # 2. `--expand all` reproduces the full pre-D4 payload; compact is >10x smaller.
            full_out = _run_cli("--json", "--expand", "all")
            full_bytes = len(full_out.encode("utf-8"))
            full_model = ProposalReviewSummary.model_validate_json(full_out)
            assert len(full_model.changes) == 25
            assert len(full_model.groups) == 2
            assert full_model.blast_radius is not None
            assert len(full_model.blast_radius.roots) == 25
            assert len(full_model.blast_radius.dependents) == 47
            assert all(
                CLAIM_FULL_RE.fullmatch(item.claim) for item in full_model.blast_radius.dependents
            )
            claim = full_model.changes[0].change.claim
            assert claim and CLAIM_FULL_RE.fullmatch(claim)
            assert claim in _run_cli("--full-ids")
            assert claim not in _run_cli()
            assert compact_bytes < 4_000, f"expected compact JSON < 4 KB, got {compact_bytes}"
            assert full_bytes > 20_000, f"expected full JSON > 20 KB, got {full_bytes}"
            assert full_bytes / compact_bytes > 6

            # 3. Granular expansion flags expand only the requested sections.
            changes_only = ProposalReviewSummary.model_validate_json(
                _run_cli("--json", "--include-changes")
            )
            assert len(changes_only.changes) == 25
            assert changes_only.changes_next is None
            assert changes_only.groups == ()
            assert changes_only.blast_radius is not None
            assert changes_only.blast_radius.dependents == ()
            # --changes-limit implies --include-changes and composes with --changes-from.
            limited_page1 = ProposalReviewSummary.model_validate_json(
                _run_cli("--json", "--changes-limit", "10")
            )
            assert len(limited_page1.changes) == 10
            assert limited_page1.changes_next == 10
            limited_page2 = ProposalReviewSummary.model_validate_json(
                _run_cli("--json", "--changes-from", "10", "--changes-limit", "10")
            )
            assert len(limited_page2.changes) == 10
            assert limited_page2.changes_next == 20

            paged_changes = ProposalReviewSummary.model_validate_json(
                _run_cli("--json", "--changes-from", "0")
            )
            assert len(paged_changes.changes) == 25
            assert paged_changes.groups == ()

            groups_only = ProposalReviewSummary.model_validate_json(
                _run_cli("--json", "--include-groups")
            )
            assert groups_only.changes == ()
            assert len(groups_only.groups) == 2
            assert groups_only.blast_radius is not None
            assert groups_only.blast_radius.dependents == ()

            blast_only = ProposalReviewSummary.model_validate_json(
                _run_cli("--json", "--include-blast-radius")
            )
            assert blast_only.changes == ()
            assert blast_only.groups == ()
            assert blast_only.blast_radius is not None
            assert len(blast_only.blast_radius.roots) == 25
            assert len(blast_only.blast_radius.dependents) == 47

            # 4. Backward compatibility: HTTP default returns full summary; --detail --json works.
            http_default = transport.review_proposal(instance_id, proposal_id)
            assert isinstance(http_default, ProposalReviewSummary)
            assert len(http_default.changes) == 25
            assert len(http_default.groups) == 2
            assert http_default.blast_radius is not None
            assert len(http_default.blast_radius.dependents) == 47
            assert http_default.changes[0].change.claim == short_claim_id(claim)

            detail_out = json.loads(_run_cli("--detail", "--json"))
            assert detail_out["tag"] == "playbill-proposal-review-v1"
            assert detail_out["candidate_digest"] == compact_model.candidate_digest
            assert all(
                CLAIM_FULL_RE.fullmatch(item["claim"])
                for item in detail_out["blast_radius"]["dependents"]
            )

            # 5. Candidate-bound approval using the digest from compact --json lands cleanly.
            # Use the same workspace for signing, even if pytest's temp root
            # is under the checkout. Reviewer custody is its sibling.
            monkeypatch.setenv("CRUXIBLE_WORKSPACE", str(workspace))
            approve_res = CliRunner().invoke(
                cli,
                [
                    "--server-url",
                    "http://cruxible",
                    "--instance-id",
                    instance_id,
                    "proposal",
                    "approve",
                    proposal_id,
                    "--candidate-digest",
                    compact_model.candidate_digest,
                    "--signer-id",
                    "reviewer",
                    "--key",
                    str(reviewer.private_key_path),
                    "--yes",
                    "--json",
                ],
            )
            assert approve_res.exit_code == 0, approve_res.output
            approved_payload = json.loads(approve_res.stdout)
            assert approved_payload["candidate_digest"] == compact_model.candidate_digest
            assert approved_payload["activation"] is not None
            assert approved_payload["activation"]["accepted_coordinate"]["git_oid"]
    finally:
        get_playbill_manager().clear()
        reset_runtime_credential_store()
        reset_registry()
        reset_permissions()


def test_cli_next_json_is_compact_and_trims_alternatives_unless_verbose(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A4: cruxible next --json emits compact single-line JSON without duplicate fields."""
    from datetime import UTC, datetime

    from cruxible_client import Cruxible, Subject, cite
    from cruxible_client.contracts import NextResult

    class NoteItem(Subject):
        kind: ClassVar[str] = "a4.note"
        status: str

    http, instance_id, _key = playbill_http
    ws = tmp_path / "ws"
    ws.mkdir()
    doc = ws / "policy.md"
    doc.write_text("# Policy\n\nOriginal clause.\n", encoding="utf-8")

    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = http  # type: ignore[attr-defined]  # noqa: SLF001
    cx = Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=ws,
        clock=lambda: datetime(2026, 10, 5, 12, tzinfo=UTC),
    )
    with cx.tx(because="Seed note citing policy") as seed:
        seed.schema(NoteItem)
        seed.put(NoteItem(id="n1", status="open"), cite=cite("policy.md:3"))

    doc.write_text("# Policy\n\nUpdated clause.\n", encoding="utf-8")

    monkeypatch.setattr(
        "cruxible_core.cli.commands._common._get_client",
        lambda: transport,
    )
    slim_res = CliRunner().invoke(
        cli,
        [
            "--server-url",
            "http://testserver",
            "--instance-id",
            instance_id,
            "next",
            "--workspace-root",
            str(ws),
            "--json",
        ],
    )
    assert slim_res.exit_code == 0, slim_res.output
    slim_text = slim_res.stdout.strip()
    assert "\n" not in slim_text
    slim_model = NextResult.model_validate_json(slim_text)
    drifted = [it for it in slim_model.items if it.reason == "citation_drifted"]
    assert len(drifted) == 1
    assert "accepted_coordinate" not in drifted[0].detail
    assert drifted[0].repair is not None
    assert drifted[0].repair.operation == "cruxible.rebind"
    assert drifted[0].repair.alternatives == ()

    verbose_res = CliRunner().invoke(
        cli,
        [
            "--server-url",
            "http://testserver",
            "--instance-id",
            instance_id,
            "next",
            "--workspace-root",
            str(ws),
            "--json",
            "--verbose",
        ],
    )
    assert verbose_res.exit_code == 0, verbose_res.output
    assert "\n" in verbose_res.stdout.strip()
    verbose_model = NextResult.model_validate_json(verbose_res.stdout)
    v_drifted = [it for it in verbose_model.items if it.reason == "citation_drifted"]
    assert len(v_drifted) == 1
    assert "accepted_coordinate" not in v_drifted[0].detail
    assert v_drifted[0].repair is not None
    assert len(v_drifted[0].repair.alternatives) >= 1
    for alt in v_drifted[0].repair.alternatives:
        assert "expected_coordinate" not in alt.arguments
    assert len(slim_text) < len(verbose_res.stdout)


def test_proposal_review_hoists_repeated_citations_and_cited_texts(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """A4: sibling claims deduplicate repeated exact citations and repeated excerpt texts."""
    from datetime import UTC, datetime

    from cruxible_client import Cruxible, Subject, cite

    class Sibling(Subject):
        kind: ClassVar[str] = "a4.sibling"
        status: str

    http, instance_id, _key = playbill_http
    ws = tmp_path / "ws"
    ws.mkdir()
    excerpt = "Shared authoritative policy text for deduplication verification. " * 6
    (ws / "policy.md").write_text(f"# Policy\n\n## Clause\n{excerpt}\n", encoding="utf-8")
    (ws / "mirror.md").write_text(f"# Mirror\n\n## Clause\n{excerpt}\n", encoding="utf-8")

    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = http  # type: ignore[attr-defined]  # noqa: SLF001
    cx = Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=ws,
        clock=lambda: datetime(2026, 10, 5, 12, tzinfo=UTC),
    )
    with cx.tx(because="Seed vocabulary and baseline capture") as seed:
        seed.schema(Sibling)
        seed.put(Sibling(id="base", status="ok"), cite=cite("policy.md:4"))

    base_proof = cx.get(Sibling, "base").proof("status")
    assert base_proof is not None and base_proof.captures
    shared_cap = base_proof.captures[0]

    # Case A: 5 sibling claims citing the same workspace passage -> cited_texts.
    with cx.tx(because="Propose 5 workspace-cited siblings", accept="never") as tx_ws:
        for i in range(5):
            tx_ws.put(Sibling(id=f"ws-{i}", status="open"), cite=cite("policy.md:4"))
    assert tx_ws.receipt is not None and tx_ws.receipt.proposal_id is not None
    ws_summary = transport.review_proposal(instance_id, tx_ws.receipt.proposal_id, groups=False)
    assert isinstance(ws_summary, ProposalReviewSummary)
    ws_status_changes = [ch for ch in ws_summary.changes if ch.change.field == "status"]
    assert len(ws_status_changes) == 5
    assert len(ws_summary.cited_texts) == 1
    ws_tref = next(iter(ws_summary.cited_texts))
    assert "Shared authoritative policy text" in ws_summary.cited_texts[ws_tref]
    for ch in ws_status_changes:
        assert len(ch.citations) == 1
        assert ch.citations[0].text is None
        assert ch.citations[0].text_ref == ws_tref
        resolved = ws_summary.resolve_citations(ch)
        assert len(resolved) == 1 and resolved[0].text == ws_summary.cited_texts[ws_tref]
        assert resolved[0].text_ref is None
        assert resolved[0].model_dump(mode="json")["origin"] == "independent:proposer_asserted"
    assert "proposer-asserted file origin, unverified by daemon" in str(ws_summary)
    assert "Shared authoritative policy text" in str(ws_summary)

    # Case A2: 2 sibling claims citing distinct files with identical excerpt bytes -> cited_texts.
    with cx.tx(
        because="Propose 2 claims with identical text from distinct sources", accept="never"
    ) as tx_txt:
        tx_txt.put(Sibling(id="txt-a", status="open"), cite=cite("policy.md:4"))
        tx_txt.put(Sibling(id="txt-b", status="open"), cite=cite("mirror.md:4"))
    assert tx_txt.receipt is not None and tx_txt.receipt.proposal_id is not None
    txt_summary = transport.review_proposal(instance_id, tx_txt.receipt.proposal_id, groups=False)
    assert isinstance(txt_summary, ProposalReviewSummary)
    txt_changes = [ch for ch in txt_summary.changes if ch.change.field == "status"]
    assert len(txt_changes) == 2
    tref = txt_changes[0].citations[0].text_ref
    assert tref is not None and tref in txt_summary.cited_texts
    assert "Shared authoritative policy text" in txt_summary.cited_texts[tref]
    assert {c.citations[0].source for c in txt_changes} == {"doc-policy.md", "doc-mirror.md"}
    assert all(c.citations[0].text is None and c.citations[0].text_ref == tref for c in txt_changes)
    assert "Shared authoritative policy text" in str(txt_summary)

    # Case B: 5 sibling claims citing the exact same Capture handle -> citations + citation_refs.
    with cx.tx(because="Propose 5 shared-capture siblings", accept="never") as tx_cap:
        for i in range(5):
            tx_cap.put(Sibling(id=f"cap-{i}", status="open"), cite=cite(shared_cap))
    assert tx_cap.receipt is not None and tx_cap.receipt.proposal_id is not None
    cap_summary = transport.review_proposal(instance_id, tx_cap.receipt.proposal_id, groups=False)
    assert isinstance(cap_summary, ProposalReviewSummary)
    cap_status_changes = [ch for ch in cap_summary.changes if ch.change.field == "status"]
    assert len(cap_status_changes) == 5
    assert len(cap_summary.citations) == 1
    assert cap_summary.cited_texts == {}
    cit_key = next(iter(cap_summary.citations))
    for ch in cap_status_changes:
        assert ch.citations == ()
        assert ch.citation_refs == (cit_key,)
        resolved = cap_summary.resolve_citations(ch)
        assert len(resolved) == 1 and resolved[0].text is not None
        assert resolved[0].origin == "independent:proposer_asserted"
    assert "proposer-asserted file origin, unverified by daemon" in str(cap_summary)
    assert "Shared authoritative policy text" in str(cap_summary)

    # Case C: single claim with no repeated citation keeps inline text and omits pools.
    with cx.tx(because="Propose 1 single claim", accept="never") as tx_one:
        tx_one.put(Sibling(id="solo", status="open"), cite=cite("policy.md:4"))
    assert tx_one.receipt is not None and tx_one.receipt.proposal_id is not None
    one_summary = transport.review_proposal(instance_id, tx_one.receipt.proposal_id, groups=False)
    assert isinstance(one_summary, ProposalReviewSummary)
    assert one_summary.citations == {}
    assert one_summary.cited_texts == {}
    dumped = one_summary.model_dump(mode="json")
    assert "citations" not in dumped
    assert "cited_texts" not in dumped
    solo_status = [ch for ch in one_summary.changes if ch.change.field == "status"]
    assert len(solo_status) == 1 and solo_status[0].citations[0].text is not None
