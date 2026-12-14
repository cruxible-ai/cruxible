"""Core 0.8 W4B tests for ``dev.roadmap_item/sdk-coverage-file-bundles``.

Covers ratified rulings gen 549 (``core-080-starlette-coveragename-2026-12-13``) and
gen 554 (``core-080-starlette-selectionrules-2026-12-13``) plus high-level file bundles:
- One reusable file selection (``cx.file(...).lines(...)`` / ``.bytes(...)`` / ``.section(...)``)
  working across ``cx.coverage(passage)`` and ``cite=passage``
- Selection-time existence & range validation vs deferred citation-only checks (repeated,
  blank, oversized ranges allowed in ``cx.coverage``, refused in ``cite=``)
- Stale-file protection across every drift window (before coverage, before write, between
  coverage and write, and between ``tx.update`` and ``tx.commit``); accepted citations
  remain pinned to their original Captures
- ``cx.coverage(...)`` accepting paths, selections, batches, ``all_files=True``,
  ``bindings=``, pinned ``cx.at(coord)``, and exact parity with ``cruxible coverage resolve``
- High-level ``cx.files.compile`` / ``check`` / ``propose`` (live & frozen bundles) with
  exact parity against ``cruxible files compile|check|propose``
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from cruxible_client import (
    CoverageReport,
    CoverageSdkError,
    Cruxible,
    FileBundleCheckReport,
    FileBundleProposalResult,
    StaleFileSelectionError,
    Subject,
)
from cruxible_client.authoring.files import FileProposeResolutionError
from cruxible_client.authoring.sdk_types import SourceAnchorNotUnique, SourceSelectionError
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.cli.main import cli
from tests.test_server.conftest import _fresh_playbill_http


class Control(Subject):
    kind = "sec.control"
    status: str | None = None
    summary: str | None = None


def _make_world(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    require_independent_approval: bool = False,
) -> tuple[Any, TestClient, Cruxible, CruxibleClient, str, Path, Path]:
    gen = _fresh_playbill_http(
        tmp_path / "server",
        monkeypatch,
        require_independent_approval=require_independent_approval,
    )
    test_client, instance_id, reviewer_key = next(gen)
    http_client = CruxibleClient(base_url="http://testserver")
    http_client._client._client = test_client  # type: ignore[attr-defined]  # noqa: SLF001
    ws = tmp_path / "ws"
    ws.mkdir()
    cx = Cruxible._from_client(http_client, instance_id=instance_id, workspace=ws)  # noqa: SLF001
    return gen, test_client, cx, http_client, instance_id, ws, reviewer_key


def _close_world(gen: Any) -> None:
    try:
        next(gen)
    except StopIteration:
        pass


def _write_doc(ws: Path, rel: str, text: str) -> Path:
    target = ws / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def test_reusable_file_selection_coverage_and_cite_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One ``cx.file(...).lines(...)`` selection works across coverage -> write -> coverage."""
    gen, _tc, cx, _http, _iid, ws, _key = _make_world(tmp_path, monkeypatch)
    try:
        with cx.tx(because="Seed Control schema") as tx:
            tx.schema(Control)

        _write_doc(
            ws,
            "docs/security.md",
            (
                "# Security Policy\n"
                "All production tokens expire within 24 hours.\n"
                "Every webhook signature is verified with HMAC-SHA256.\n"
                "Audit logs are retained for 365 days.\n"
            ),
        )
        cx.files.add("sec-doc", "docs/security.md")

        # 1. Create one reusable selection and inspect coverage BEFORE any Claims exist.
        passage = cx.file("docs/security.md").lines(2, 3)
        before = cx.coverage(passage)
        assert isinstance(before, CoverageReport)
        assert before.health == "complete"
        assert before.completeness.complete is True
        assert before.completeness.absence_is_factual is True
        assert before.summary.none == 1
        assert before.affected_claims == ()
        assert before.cited_passages == ()

        # 2. Reuse the EXACT SAME selection directly in cite= on a governed write.
        with cx.tx(because="Record token expiry control") as tx:
            tx.put(Control(id="c-1", status="active"), cite=passage)
        assert tx.receipt is not None and tx.receipt.status == "accepted"

        # 3. Reuse the EXACT SAME selection again in cx.coverage(passage) -> exact match!
        after = cx.coverage(passage)
        assert after.health in ("complete", "partial")
        assert after.completeness.observed_sources_complete is True
        assert after.summary.exact == 1
        assert after.summary.drifted == 0
        # Full-instance coverage scan (only_observed_sources=False) reports complete health.
        after_full = cx.coverage(passage, only_observed_sources=False)
        assert after_full.health == "complete"
        assert after_full.completeness.complete is True
        assert after_full.summary.exact == 1
        assert len(after.affected_claims) == 1
        claim_cov = after.affected_claims[0]
        assert claim_cov.subject == "sec.control/c-1"
        assert claim_cov.field == "status"
        assert claim_cov.match_state == "exact"
        assert claim_cov.source_id == "sec-doc"
        assert claim_cov.path == "docs/security.md"
        assert len(claim_cov.capture_digests) == 1

        assert len(after.cited_passages) == 1
        cited = after.cited_passages[0]
        assert cited.match_state == "exact"
        assert cited.source_id == "sec-doc"
        assert cited.start_line == 2
        assert cited.end_line == 3
        assert claim_cov.claim_id in cited.claim_ids

        # 4. Also verify .section(), .anchor(), .bytes(), and cx.set(evidence=...) work cleanly.
        sec_sel = cx.file("docs/security.md").section("Security Policy")
        assert cx.coverage(sec_sel).summary.exact == 1
        anchor_sel = cx.file("docs/security.md").anchor("Audit logs are retained for 365 days.")
        with cx.tx(because="Record audit retention summary") as tx2:
            tx2.update(Control, "c-1", summary="365d", cite=anchor_sel)
        assert tx2.receipt is not None and tx2.receipt.status == "accepted"
        assert len(cx.coverage("docs/security.md").affected_claims) == 2

        # Single-line .bytes() works in both coverage and cite=.
        raw_bytes = (ws / "docs/security.md").read_bytes()
        needle = b"Audit logs are retained for 365 days."
        off = raw_bytes.index(needle)
        byte_sel = cx.file("docs/security.md").bytes(off, off + len(needle))
        assert cx.coverage(byte_sel).summary.exact == 1
        cx.set(
            "sec.control/c-1",
            "sec.control.summary",
            "365d-verified",
            because="Re-verify",
            evidence=byte_sel,
        )
    finally:
        _close_world(gen)


def test_selection_validation_repeated_blank_and_oversized_ranges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Range/existence validate at selection time; citation-only checks defer to cite=."""
    gen, _tc, cx, _http, _iid, ws, _key = _make_world(tmp_path, monkeypatch)
    try:
        with cx.tx(because="Seed Control schema") as tx:
            tx.schema(Control)

        # File with repeated line and blank line.
        _write_doc(
            ws,
            "docs/repeated.md",
            ("Header unique line\nRepeated clause\nMiddle unique line\n\nRepeated clause\n"),
        )
        cx.files.add("rep-doc", "docs/repeated.md")

        # Oversized file (> 200 lines AND > 16384 bytes).
        big_lines = [f"Line {i:03d}: " + ("x" * 90) for i in range(1, 225)]
        _write_doc(ws, "docs/big.md", "\n".join(big_lines) + "\n")
        cx.files.add("big-doc", "docs/big.md")

        # Missing file registered in catalog then deleted before selection.
        missing_path = _write_doc(ws, "docs/vanished.md", "temporary\n")
        cx.files.add("vanished-doc", "docs/vanished.md")
        missing_path.unlink()

        # 1. Invalid ranges and missing file refuse IMMEDIATELY at selection time.
        with pytest.raises(SourceSelectionError):
            cx.file("docs/vanished.md")
        with pytest.raises(SourceSelectionError):
            cx.file("docs/repeated.md").lines(1, 99)
        with pytest.raises(SourceSelectionError):
            cx.file("docs/repeated.md").lines(4, 2)
        with pytest.raises(SourceSelectionError):
            cx.file("docs/repeated.md").lines(0, 1)
        with pytest.raises(SourceSelectionError):
            cx.file("docs/repeated.md").bytes(10, 5)
        with pytest.raises(SourceSelectionError):
            cx.file("docs/repeated.md").bytes(0, 999_999)

        # 2. Repeated passage: ALLOWED at selection & in cx.coverage, REFUSED in cite=!
        rep_sel = cx.file("docs/repeated.md").lines(2, 2)
        rep_cov = cx.coverage(rep_sel)
        assert rep_cov.health == "complete"
        assert rep_cov.summary.none == 1
        with pytest.raises(SourceAnchorNotUnique):
            with cx.tx(because="Attempt citing repeated line") as tx:
                tx.put(Control(id="c-rep", status="active"), cite=rep_sel)
        with pytest.raises(SourceAnchorNotUnique):
            rep_sel.observation()

        # 3. Blank range: ALLOWED at selection & in cx.coverage, REFUSED in cite=!
        blank_sel = cx.file("docs/repeated.md").lines(4, 4)
        assert cx.coverage(blank_sel).health == "complete"
        with pytest.raises(SourceSelectionError, match="blank"):
            with cx.tx(because="Attempt citing blank line") as tx:
                tx.put(Control(id="c-blank", status="active"), cite=blank_sel)

        # 4. Oversized range (> 200 lines and > 16384 bytes): ALLOWED in coverage, REFUSED in cite=!
        big_sel = cx.file("docs/big.md").lines(1, 210)
        big_cov = cx.coverage(big_sel)
        assert big_cov.health == "complete"
        assert big_cov.summary.none == 1
        with pytest.raises(SourceSelectionError, match="at most"):
            with cx.tx(because="Attempt citing oversized line range") as tx:
                tx.put(Control(id="c-big", status="active"), cite=big_sel)

        # Oversized by bytes alone (<= 200 lines, > 16384 bytes): coverage ok, cite refuses!
        big_bytes_sel = cx.file("docs/big.md").lines(1, 185)
        assert len(big_bytes_sel.selected_bytes) > 16384
        assert cx.coverage(big_bytes_sel).health == "complete"
        with pytest.raises(SourceSelectionError, match="16384"):
            with cx.tx(because="Attempt citing >16KB range") as tx:
                tx.put(Control(id="c-big-bytes", status="active"), cite=big_bytes_sel)
    finally:
        _close_world(gen)


def test_stale_file_selection_refuses_every_drift_window_and_preserves_accepted_citations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """File drift before coverage, before write, between them, or before commit refuses."""
    gen, _tc, cx, _http, _iid, ws, _key = _make_world(tmp_path, monkeypatch)
    try:
        with cx.tx(because="Seed Control schema") as tx:
            tx.schema(Control)

        doc_path = _write_doc(
            ws,
            "docs/security.md",
            (
                "# Policy\n"
                "Version 1: TLS 1.3 required everywhere.\n"
                "Version 1: MFA required for admins.\n"
            ),
        )
        cx.files.add("sec-doc", "docs/security.md")

        # Window A: Drift BEFORE cx.coverage(passage).
        sel_a = cx.file("docs/security.md").lines(2, 2)
        doc_path.write_text(
            "# Policy\n"
            "Version 2: TLS 1.3 required everywhere.\n"
            "Version 1: MFA required for admins.\n",
            encoding="utf-8",
        )
        with pytest.raises(StaleFileSelectionError) as err_a:
            cx.coverage(sel_a)
        assert err_a.value.code == "cruxible.sdk.stale_file_selection"
        assert "Reselect" in str(err_a.value)

        # Window B: Drift BEFORE cite=passage (without coverage in between).
        sel_b = cx.file("docs/security.md").lines(2, 2)
        doc_path.write_text(
            "# Policy\n"
            "Version 3: TLS 1.3 required everywhere.\n"
            "Version 1: MFA required for admins.\n",
            encoding="utf-8",
        )
        with pytest.raises(StaleFileSelectionError):
            with cx.tx(because="Should refuse stale cite") as tx:
                tx.put(Control(id="c-stale-b", status="active"), cite=sel_b)

        # Window C: Drift BETWEEN cx.coverage(passage) and cite=passage.
        sel_c = cx.file("docs/security.md").lines(2, 2)
        assert cx.coverage(sel_c).health == "complete"
        doc_path.write_text(
            "# Policy\n"
            "Version 4: TLS 1.3 required everywhere.\n"
            "Version 1: MFA required for admins.\n",
            encoding="utf-8",
        )
        with pytest.raises(StaleFileSelectionError):
            with cx.tx(because="Should refuse drift after coverage") as tx:
                tx.put(Control(id="c-stale-c", status="active"), cite=sel_c)

        # Window D: Drift BETWEEN tx.put(..., cite=passage) and tx.commit()!
        sel_d = cx.file("docs/security.md").lines(2, 2)
        with pytest.raises(StaleFileSelectionError):
            with cx.tx(because="Should refuse drift before commit") as tx:
                tx.put(Control(id="c-stale-d", status="active"), cite=sel_d)
                # Mutate disk AFTER staging tx.put but BEFORE tx.commit() on __exit__!
                doc_path.write_text(
                    "# Policy\nVersion 5: TLS 1.3 required everywhere.\n"
                    "Version 1: MFA required for admins.\n",
                    encoding="utf-8",
                )
        # Confirm nothing was written by any of the refused attempts.
        assert cx.list(Control) == []

        # Window E: Accepted citation stays pinned to its original Capture after later edits!
        sel_ok = cx.file("docs/security.md").lines(2, 2)
        with cx.tx(because="Accept control citing Version 5") as tx_ok:
            tx_ok.put(Control(id="c-live", status="active"), cite=sel_ok)
        assert tx_ok.receipt is not None and tx_ok.receipt.status == "accepted"

        orig_cov = cx.coverage("docs/security.md")
        assert orig_cov.summary.exact == 1
        orig_capture = orig_cov.affected_claims[0].capture_digests[0]

        # Edit cited line on disk: old selection is stale, fresh coverage reports drifted,
        # and the accepted Claim remains pinned to orig_capture!
        doc_path.write_text(
            "# Policy\nVersion 6: TLS 1.3 + mTLS required.\nVersion 1: MFA required for admins.\n",
            encoding="utf-8",
        )
        with pytest.raises(StaleFileSelectionError):
            cx.coverage(sel_ok)

        drifted_cov = cx.coverage("docs/security.md")
        assert drifted_cov.health in ("complete", "partial")
        assert drifted_cov.completeness.observed_sources_complete is True
        assert drifted_cov.summary.drifted == 1
        assert drifted_cov.affected_claims[0].match_state == "drifted"
        assert drifted_cov.affected_claims[0].capture_digests == (orig_capture,)
    finally:
        _close_world(gen)


def test_coverage_batches_bindings_pinned_and_cli_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``cx.coverage`` supports paths, batches, bindings, pinned coords, and matches CLI JSON."""
    from cruxible_core.cli.commands import playbill as playbill_cli

    gen, _tc, cx, http_client, instance_id, ws, _key = _make_world(tmp_path, monkeypatch)
    try:
        with cx.tx(because="Seed Control schema") as tx:
            tx.schema(Control)

        _write_doc(ws, "docs/a.md", "Alpha line 1\nAlpha governed rule.\n")
        _write_doc(ws, "docs/b.md", "Beta line 1\nBeta governed rule.\n")
        _write_doc(ws, "docs/unbound.md", "Unbound file text.\n")
        cx.files.add("doc-a", "docs/a.md")
        cx.files.add("doc-b", "docs/b.md")

        coord_empty = http_client.head(instance_id).coordinate

        sel_a = cx.file("docs/a.md").lines(2, 2)
        sel_b = cx.file("docs/b.md").lines(2, 2)
        with cx.tx(because="Cite both a and b") as tx:
            tx.put(Control(id="c-a", status="active"), cite=sel_a)
            tx.put(Control(id="c-b", status="active"), cite=sel_b)

        # 1. Batch of mixed selections + paths + inline PATH:START-END.
        batch_cov = cx.coverage([sel_a, "docs/b.md:2-2"])
        assert batch_cov.health in ("complete", "partial")
        assert batch_cov.completeness.observed_sources_complete is True
        assert batch_cov.summary.exact == 2
        assert {c.subject for c in batch_cov.affected_claims} == {
            "sec.control/c-a",
            "sec.control/c-b",
        }

        # 2. all_files=True inspects every bound file.
        all_cov = cx.coverage(all_files=True)
        assert all_cov.summary.exact == 2
        assert len(all_cov.spans) == 2

        # 3. Unbound file refuses cleanly (NEVER infers from filename).
        with pytest.raises(CoverageSdkError) as unbound_err:
            cx.coverage("docs/unbound.md")
        assert unbound_err.value.code == "cruxible.coverage.unbound_path"

        # Explicit bindings= allows resolving an uncatalogued path under a declared logical source.
        bound_cov = cx.coverage(
            "docs/unbound.md",
            bindings={"docs/unbound.md": "external:unbound-src"},
        )
        assert bound_cov.health in ("complete", "partial")
        assert bound_cov.completeness.observed_sources_complete is True
        assert bound_cov.summary.none == 1

        # 4. Pinned session resolves coverage at the historical coordinate!
        snap = cx.at(coord_empty)
        hist_cov = snap.coverage("docs/a.md")
        assert hist_cov.coordinate.git_oid == coord_empty.git_oid
        assert hist_cov.summary.none == 1
        assert hist_cov.affected_claims == ()

        # 5. Exact parity with CLI `cruxible coverage resolve --file docs/a.md --json`!
        monkeypatch.setattr(
            playbill_cli,
            "_server_call",
            lambda fn, **_kw: fn(http_client, instance_id),
        )
        runner = CliRunner()
        cli_res = runner.invoke(
            cli,
            ["coverage", "resolve", "--root", str(ws), "--file", "docs/a.md", "--json"],
        )
        assert cli_res.exit_code == 0, cli_res.output
        cli_json = json.loads(cli_res.output)
        sdk_cov = cx.coverage(Path("docs/a.md"))
        assert sdk_cov.result == cli_json
        assert sdk_cov.health == cli_json["health"]
        assert sdk_cov.completeness.global_scan_complete == cli_json["global_scan_complete"]
        assert sdk_cov.summary.exact == cli_json["summary"]["exact"]
    finally:
        _close_world(gen)


def test_file_bundles_compile_check_propose_and_cli_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``cx.files.compile|check|propose`` match CLI ``cruxible files`` end-to-end."""
    from cruxible_core.cli.commands import playbill as playbill_cli

    gen, _tc, cx, http_client, instance_id, ws, reviewer_key = _make_world(
        tmp_path, monkeypatch, require_independent_approval=True
    )
    try:
        signer = cx.signer("reviewer", key=reviewer_key)
        guide_path = _write_doc(ws, "docs/guide.md", "# Guide\nVersion 1.\n")
        _write_doc(ws, "docs/notes.md", "# Notes\nEvidence only.\n")

        cx.files.add(
            "guide",
            "docs/guide.md",
            document_id="sec-guide",
            document_kind="policy",
            title="Security Guide",
            media_type="text/markdown",
            governance_scope=("security",),
        )
        cx.files.add("notes", "docs/notes.md")

        monkeypatch.setattr(
            playbill_cli,
            "_server_call",
            lambda fn, **_kw: fn(http_client, instance_id),
        )
        runner = CliRunner()

        # 1. Compile bundle & check alignment (SDK vs CLI parity).
        bundle_out = tmp_path / "frozen.bundle.json"
        bundle = cx.files.compile(output=bundle_out)
        assert bundle_out.is_file()
        assert len(bundle.documents) == 1
        assert bundle.documents[0].source.name == "guide"

        sdk_check = cx.files.check()
        assert isinstance(sdk_check, FileBundleCheckReport)
        assert sdk_check.by_name["guide"].state == "untracked"

        cli_check = runner.invoke(
            cli,
            ["files", "check", "--root", str(ws), "--json"],
        )
        assert cli_check.exit_code == 0, cli_check.output
        cli_check_json = json.loads(cli_check.output)
        assert sdk_check.to_dict() == cli_check_json

        # 2. Evidence-only entry refuses cleanly via shared resolve_propose_file.
        with pytest.raises(FileProposeResolutionError) as ev_err:
            cx.files.propose("docs/notes.md", proposal_name="bad-notes")
        assert ev_err.value.reason == "evidence_only"

        # 3. Propose live by workspace path (resolving to canonical source.name 'guide').
        prop_res = cx.files.propose("docs/guide.md", proposal_name="guide-v1", accept="never")
        assert isinstance(prop_res, FileBundleProposalResult)
        assert prop_res.file == "guide"
        assert prop_res.refused is False
        assert prop_res.proposal_id is not None
        prop = prop_res.proposal()
        assert prop is not None
        approval = prop.approve(signer=signer, reviewed=prop.review())
        assert approval.activation is not None

        # After landing, check reports aligned!
        assert cx.files.check().by_name["guide"].state == "aligned"

        # 4. Edit file -> check reports modified -> compile frozen bundle -> dry-run & propose!
        guide_path.write_text("# Guide\nVersion 2.\n", encoding="utf-8")
        assert cx.files.check().by_name["guide"].state == "modified"
        frozen_v2 = cx.files.compile()

        # Frozen bundle matches source.name only (refuses workspace path, matching CLI).
        with pytest.raises(FileProposeResolutionError) as frozen_err:
            cx.files.propose("docs/guide.md", proposal_name="guide-v2", bundle=frozen_v2)
        assert frozen_err.value.reason == "bundle_target_missing"

        # Dry-run parity with CLI `cruxible files propose --dry-run --json`.
        sdk_dry = cx.files.propose(
            "guide", proposal_name="guide-v2", bundle=frozen_v2, dry_run=True
        )
        assert sdk_dry.status == "would_propose"
        assert sdk_dry.refused is False

        cli_bundle_path = tmp_path / "cli_v2.bundle.json"
        cli_bundle_path.write_text(
            json.dumps(frozen_v2.model_dump(mode="json")),
            encoding="utf-8",
        )
        cli_dry = runner.invoke(
            cli,
            [
                "files",
                "propose",
                "--bundle",
                str(cli_bundle_path),
                "--file",
                "guide",
                "--name",
                "guide-v2",
                "--dry-run",
                "--json",
            ],
        )
        assert cli_dry.exit_code == 0, cli_dry.output
        cli_dry_json = json.loads(cli_dry.output)
        assert sdk_dry.inspection.status == cli_dry_json["status"]

        # Propose from frozen bundle, approve, and verify aligned!
        prop_v2 = cx.files.propose(
            "guide", proposal_name="guide-v2", bundle=frozen_v2, accept="never"
        )
        assert prop_v2.proposal_id is not None
        p2 = prop_v2.proposal()
        assert p2 is not None
        p2.approve(signer=signer, reviewed=p2.review())
        assert cx.files.check().by_name["guide"].state == "aligned"
    finally:
        _close_world(gen)


def test_stale_selection_refused_on_post_preflight_mutation_and_same_tx_edit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1 P1 #1: locked selection refuses silent retargeting on mid-commit and same-tx edits."""
    from cruxible_client.authoring import doc_writes as _doc_writes
    from cruxible_client.authoring import selectors as _selectors

    gen, _tc, cx, _hc, _iid, workspace, _key = _make_world(tmp_path, monkeypatch)
    try:
        with cx.tx(because="Define schema for mid-commit stale-selection regression") as tx:
            tx.schema(Control)

        sec = workspace / "docs" / "security.md"
        sec.parent.mkdir(parents=True, exist_ok=True)
        original_text = (
            "# Security Policy\n\n"
            "## Controls\n\n"
            "Line five enforces signed artifacts.\n"
            "Line six enforces key rotation.\n"
        )
        sec.write_text(original_text, encoding="utf-8")
        cx.sources.add("docs/security.md", because="Register security doc")

        # Case 1: File mutates AFTER verify_request_selection_observations preflight and BEFORE
        # doc_writes.py re-reads the file during commit!
        passage1 = cx.file("docs/security.md").lines(5, 6)
        real_verify = _selectors.verify_request_selection_observations
        mutated_once = False

        def _mutate_after_preflight(*args: Any, **kwargs: Any) -> None:
            nonlocal mutated_once
            real_verify(*args, **kwargs)
            if not mutated_once:
                mutated_once = True
                sec.write_text(
                    original_text.replace("signed artifacts", "MUTATED artifacts"),
                    encoding="utf-8",
                )

        monkeypatch.setattr(
            _selectors, "verify_request_selection_observations", _mutate_after_preflight
        )
        with pytest.raises(StaleFileSelectionError):
            with cx.tx(because="Must refuse post-preflight file drift") as tx:
                tx.put(Control(id="race-1", status="active"), cite=passage1)
        assert mutated_once is True
        assert not cx.query("sec.control").rows

        # Case 2: File mutates AFTER doc_writes.py builds observations and RIGHT BEFORE
        # client.write(...) executes!
        monkeypatch.setattr(_selectors, "verify_request_selection_observations", real_verify)
        sec.write_text(original_text, encoding="utf-8")
        passage2 = cx.file("docs/security.md").lines(5, 6)
        real_lines = _doc_writes.FileSelector.lines
        mutated_after_obs = False

        def _mutate_after_doc_obs(self_sel: Any, start: int, end: int) -> Any:
            nonlocal mutated_after_obs
            selected = real_lines(self_sel, start, end)
            if not mutated_after_obs and self_sel.path.resolve() == sec.resolve():
                mutated_after_obs = True
                sec.write_text(
                    original_text.replace("key rotation", "TAMPERED rotation"),
                    encoding="utf-8",
                )
            return selected

        monkeypatch.setattr(_doc_writes.FileSelector, "lines", _mutate_after_doc_obs)
        with pytest.raises(StaleFileSelectionError):
            with cx.tx(because="Must refuse post-observation pre-submit drift") as tx:
                tx.put(Control(id="race-2", status="active"), cite=passage2)
        assert mutated_after_obs is True
        assert not cx.query("sec.control").rows

        # Case 3: Same-transaction doc edit mutates the file a locked selection came from.
        monkeypatch.setattr(_doc_writes.FileSelector, "lines", real_lines)
        sec.write_text(original_text, encoding="utf-8")
        passage3 = cx.file("docs/security.md").lines(5, 6)
        with pytest.raises(StaleFileSelectionError):
            with cx.tx(because="Must refuse same-tx mutation of locked selection") as tx:
                created = tx.put(Control(id="race-3", status="active"), cite=passage3)
                tx.note(
                    "docs/security.md",
                    heading="Appended Note",
                    text="Edits the same file inside this tx.",
                    about=[created],
                )
        assert not cx.query("sec.control").rows
    finally:
        _close_world(gen)


def test_coverage_completeness_all_facets_and_match_provenance_promotion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1 P2 #3: completeness reflects omitted cards/spans; promotion updates source and path."""
    from cruxible_client.authoring.coverage_sdk import _build_coverage_report
    from cruxible_client.contracts._root import CoverageResult

    gen, _tc, cx, _hc, _iid, _workspace, _key = _make_world(tmp_path, monkeypatch)
    try:
        coord = cx.coordinate
        base_payload: dict[str, Any] = {
            "health": "complete",
            "global_scan_complete": True,
            "truncation_reason_codes": [],
            "watcher_health": "fresh",
            "coverage": {
                "requested_facets": ["coverage"],
                "available_facets": ["coverage"],
                "omitted_for_access": [],
                "truncated_facets": [],
                "reason_codes": [],
            },
            "summary": {
                "exact": 1,
                "drifted": 0,
                "candidate": 0,
                "none": 0,
                "returned_spans": 1,
                "omitted_card_count": 0,
            },
            "spans": [
                {
                    "request": {"source": {"plane": "external", "identity": "src-b"}},
                    "match_state": "candidate",
                    "health": "complete",
                    "absence_is_factual": False,
                    "omitted_card_count": 0,
                    "coverage": {
                        "requested_facets": ["coverage"],
                        "available_facets": ["coverage"],
                        "omitted_for_access": [],
                        "truncated_facets": [],
                        "reason_codes": [],
                    },
                    "cards": [
                        {
                            "observed_source": {"plane": "external", "identity": "src-b"},
                            "match_state": "candidate",
                            "claim_addresses": [{"artifact_path": "claims/CLM-111111111111.json"}],
                            "capture_digests": ["sha256:" + "b" * 64],
                            "expected_commitment_digest": "sha256:" + "1" * 64,
                            "line_overlay": {
                                "start_byte": 0,
                                "end_byte": 10,
                                "start_line": 1,
                                "end_line": 1,
                            },
                        }
                    ],
                },
                {
                    "request": {"source": {"plane": "external", "identity": "src-a"}},
                    "match_state": "exact",
                    "health": "complete",
                    "absence_is_factual": False,
                    "omitted_card_count": 0,
                    "coverage": {
                        "requested_facets": ["coverage"],
                        "available_facets": ["coverage"],
                        "omitted_for_access": [],
                        "truncated_facets": [],
                        "reason_codes": [],
                    },
                    "cards": [
                        {
                            "observed_source": {"plane": "external", "identity": "src-a"},
                            "match_state": "exact",
                            "claim_addresses": [{"artifact_path": "claims/CLM-111111111111.json"}],
                            "capture_digests": ["sha256:" + "a" * 64],
                            "expected_commitment_digest": "sha256:" + "2" * 64,
                            "line_overlay": {
                                "start_byte": 12,
                                "end_byte": 24,
                                "start_line": 2,
                                "end_line": 2,
                            },
                        }
                    ],
                },
            ],
        }
        paths_by_source = {
            ("external", "src-a"): "docs/a.md",
            ("external", "src-b"): "docs/b.md",
        }

        # 1. Match promotion from candidate (src-b) -> exact (src-a) updates source_id & path too!
        raw_ok = CoverageResult(coordinate=coord, result=base_payload, claims=())
        report_ok = _build_coverage_report(
            raw_ok,
            paths_by_source=paths_by_source,
            only_observed_sources=False,
        )
        assert report_ok.completeness.complete is True
        assert len(report_ok.affected_claims) == 1
        promoted = report_ok.affected_claims[0]
        assert promoted.match_state == "exact"
        assert promoted.source_id == "src-a"
        assert promoted.path == "docs/a.md"
        assert promoted.start_line == 2 and promoted.end_line == 2

        # 2. Omitted cards must mark BOTH complete and observed_sources_complete False!
        omitted_payload = json.loads(json.dumps(base_payload))
        omitted_payload["summary"]["omitted_card_count"] = 2
        omitted_payload["spans"][0]["omitted_card_count"] = 2
        omitted_payload["spans"][0]["coverage"]["truncated_facets"] = ["coverage"]
        omitted_report = _build_coverage_report(
            CoverageResult(coordinate=coord, result=omitted_payload, claims=()),
            paths_by_source=paths_by_source,
            only_observed_sources=True,
        )
        assert omitted_report.completeness.complete is False
        assert omitted_report.completeness.observed_sources_complete is False
        assert omitted_report.completeness.omitted_card_count == 2
        assert omitted_report.completeness.absence_is_factual is False

        # 3. Partial/denied span health (beyond foreign evidence_index_truncated) marks incomplete!
        partial_payload = json.loads(json.dumps(base_payload))
        partial_payload["health"] = "partial"
        partial_payload["global_scan_complete"] = False
        partial_payload["truncation_reason_codes"] = ["evidence_index_truncated"]
        partial_payload["spans"][0]["health"] = "partial"
        partial_payload["spans"][0]["coverage"]["reason_codes"] = [
            "evidence_index_truncated",
            "unscanned_selection",
        ]
        partial_report = _build_coverage_report(
            CoverageResult(coordinate=coord, result=partial_payload, claims=()),
            paths_by_source=paths_by_source,
            only_observed_sources=True,
        )
        assert partial_report.completeness.complete is False
        assert partial_report.completeness.observed_sources_complete is False
    finally:
        _close_world(gen)


def test_file_bundles_unify_workspace_relative_paths_and_enforce_pinned_sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1 P2 #4: relative bundle paths resolve against workspace (not CWD) and pinned sessions."""
    from cruxible_client.authoring.files import WorkspaceFileError

    gen, _tc, cx, _hc, _iid, workspace, _key = _make_world(
        tmp_path, monkeypatch, require_independent_approval=False
    )
    try:
        (workspace / "docs").mkdir(parents=True, exist_ok=True)
        (workspace / "docs" / "guide.md").write_text(
            "# Guide\n\nInitial version.\n", encoding="utf-8"
        )
        cx.files.add(
            "guide",
            "docs/guide.md",
            document_id="sec-guide",
            document_kind="policy",
            title="Security Guide",
            media_type="text/markdown",
            governance_scope=("security",),
        )

        # Switch CWD to an unrelated directory to prove bundle paths never resolve against CWD!
        unrelated_cwd = tmp_path / "elsewhere"
        unrelated_cwd.mkdir()
        monkeypatch.chdir(unrelated_cwd)

        # 1. compile(output="bundles/frozen.json") writes under workspace, refuses overwrite.
        compiled = cx.files.compile(output="bundles/frozen.json")
        assert (workspace / "bundles" / "frozen.json").is_file()
        assert not (unrelated_cwd / "bundles" / "frozen.json").exists()
        with pytest.raises(WorkspaceFileError, match="already exists"):
            cx.files.compile(output="bundles/frozen.json")

        # 2. check(bundle="bundles/frozen.json") and propose(bundle="bundles/frozen.json")
        #    resolve relative to workspace even when CWD is unrelated_cwd!
        checked = cx.files.check(bundle="bundles/frozen.json")
        assert checked.bundle == compiled
        assert checked.by_name["guide"].state == "untracked"

        proposed = cx.files.propose(
            "guide",
            proposal_name="guide-rel-bundle",
            bundle="bundles/frozen.json",
            dry_run=True,
        )
        assert proposed.status == "would_propose"
        assert proposed.refused is False

        # 3. Pinned-session enforcement: advance head from coord_a -> coord_b.
        coord_a = cx.coordinate
        live_prop = cx.files.propose(
            "guide", proposal_name="guide-land", bundle="bundles/frozen.json"
        )
        assert live_prop.status == "landed"
        cx.refresh()
        coord_b = cx.coordinate
        assert coord_b != coord_a

        stale_pin = cx.at(coord_a)
        for op_name, fn in (
            ("compile", lambda: stale_pin.files.compile()),
            ("check", lambda: stale_pin.files.check()),
            ("propose", lambda: stale_pin.files.propose("guide", proposal_name="stale-p")),
        ):
            with pytest.raises(ValueError, match="only reads the live head") as exc:
                fn()
            assert coord_a.git_oid in str(exc.value), op_name

        # Explicit conflicting at= on a pinned session also refuses cleanly.
        with pytest.raises(ValueError) as bad_at_exc:
            stale_pin.files.propose("guide", proposal_name="bad-at", at=coord_b)
        assert coord_a.git_oid in str(bad_at_exc.value)

        # Session pinned AT the live head succeeds cleanly.
        live_pin = cx.at(coord_b)
        assert live_pin.files.check().by_name["guide"].state == "aligned"
    finally:
        _close_world(gen)


def test_pinned_file_bundle_compile_and_check_refuse_head_advance_race(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 P2 #4: pinned compile() and check() refuse if head advances A -> B after preflight."""
    from cruxible_client.authoring import coverage_sdk as _coverage_sdk

    gen, _tc, cx, http_client, _iid, workspace, _key = _make_world(
        tmp_path, monkeypatch, require_independent_approval=False
    )
    try:
        with cx.tx(because="Define Control schema for advancing head") as tx:
            tx.schema(Control)

        (workspace / "docs").mkdir(parents=True, exist_ok=True)
        (workspace / "docs" / "guide.md").write_text(
            "# Guide\n\nRace test document.\n", encoding="utf-8"
        )
        cx.files.add(
            "guide",
            "docs/guide.md",
            document_id="race-guide",
            document_kind="policy",
            title="Race Guide",
            media_type="text/markdown",
            governance_scope=("security",),
        )

        # Case 1: head advances A -> B after compile() preflight, before daemon returns bundle.
        coord_a = cx.coordinate
        pinned_a = cx.at(coord_a)
        real_compile = _coverage_sdk.compile_client_file_context
        raced_compile = False

        def _raced_compile(*args: Any, **kwargs: Any) -> Any:
            nonlocal raced_compile
            if not raced_compile:
                raced_compile = True
                with cx.tx(because="Advance head A -> B during compile") as tx_adv:
                    tx_adv.put(Control(id="race-compile-1", status="active"))
            return real_compile(*args, **kwargs)

        monkeypatch.setattr(_coverage_sdk, "compile_client_file_context", _raced_compile)
        raced_out = workspace / "bundles" / "must-not-exist.json"
        with pytest.raises(ValueError, match="only reads the live head") as compile_exc:
            pinned_a.files.compile(output="bundles/must-not-exist.json")
        assert raced_compile is True
        assert coord_a.git_oid in str(compile_exc.value)
        assert cx.coordinate.git_oid in str(compile_exc.value)
        assert not raced_out.exists()

        # Restore real compile helper for Case 2.
        monkeypatch.setattr(_coverage_sdk, "compile_client_file_context", real_compile)

        # Case 2: head advances B -> C after check() preflight, before daemon returns check result.
        coord_b = cx.coordinate
        assert coord_b != coord_a
        pinned_b = cx.at(coord_b)
        frozen_b = pinned_b.files.compile()
        real_check = http_client.check_file_bundle
        raced_check = False

        def _raced_check(*args: Any, **kwargs: Any) -> Any:
            nonlocal raced_check
            if not raced_check:
                raced_check = True
                with cx.tx(because="Advance head B -> C during check") as tx_adv2:
                    tx_adv2.put(Control(id="race-check-1", status="active"))
            return real_check(*args, **kwargs)

        monkeypatch.setattr(http_client, "check_file_bundle", _raced_check)
        with pytest.raises(ValueError, match="only reads the live head") as check_exc:
            pinned_b.files.check(bundle=frozen_b)
        assert raced_check is True
        assert coord_b.git_oid in str(check_exc.value)
        assert cx.coordinate.git_oid in str(check_exc.value)
    finally:
        _close_world(gen)
