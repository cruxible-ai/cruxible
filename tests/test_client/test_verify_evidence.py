"""Verify selected retained bytes independently of whole-source drift."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import ClassVar

import pytest

from cruxible_client import EvidenceVerificationResult, Subject, cite
from cruxible_client.authoring import EvidenceVerificationResult as AuthoringResult
from cruxible_client.contracts.capture_reads import BodyRestricted, CaptureRead
from tests.test_client.test_parity_papercuts_and_based_on import _make_sdk
from tests.test_server.conftest import _fresh_playbill_http


class Report(Subject):
    kind: ClassVar[str] = "demo.report"
    summary: str


@pytest.mark.parametrize("snapshot", [True, False])
def test_verify_evidence_against_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, snapshot: bool
) -> None:
    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch)
    client, instance, _ = next(gen)
    try:
        workspace = tmp_path / "ws"
        cx = _make_sdk(client, instance, workspace)
        source = workspace / "input.txt"
        content = b"one\r\n  two\r\nthree\r\nfour\r\n"
        selected = b"  two\r\nthree"
        source.write_bytes(content)
        with cx.tx(because="Define reports") as tx:
            tx.schema(Report)
        with cx.tx(because="Document two distinct selections") as tx:
            tx.put(
                Report(id="span", summary="span"),
                cite=cite(source, lines=(2, 3), snapshot=snapshot),
            )
            tx.put(
                Report(id="whole", summary="whole"),
                cite=cite(source, whole=True, snapshot=snapshot),
            )
        coord = cx.coordinate
        assert AuthoringResult is EvidenceVerificationResult
        whole = cx.verify_evidence("demo.report/whole", path="input.txt")
        assert whole.status == "verified"
        assert whole.source_matches and whole.selected_bytes_match
        assert whole.source_content_digest == whole.selected_bytes_digest
        span = cx.verify_evidence("demo.report/span", content=content, lines=(2, 3))
        assert span.status == "verified" and span.source_matches and span.selection_matches
        assert span.byte_range == (5, 5 + len(selected))
        assert span.selected_bytes_digest == "sha256:" + hashlib.sha256(selected).hexdigest()
        assert span.source_content_digest == "sha256:" + hashlib.sha256(content).hexdigest()
        digest = span.capture_digest
        assert digest is not None
        # Canonical Capture:<digest> and Capture:CAP-<prefix> refs route directly to capture().
        cap_handle = f"CAP-{digest.removeprefix('sha256:')[:12]}"
        for capture_ref in (f"Capture:{digest}", f"Capture:{cap_handle}"):
            by_ref = cx.verify_evidence(capture_ref, content=content, lines=(2, 3))
            assert by_ref.status == "verified"
            assert by_ref.capture_digest == digest
            assert by_ref.source_matches and by_ref.selection_matches
        claim = cx.get("demo.report/span").claims("summary")[0].claim
        assert (
            cx.verify_evidence(claim, path=source, byte_range=span.byte_range).status == "verified"
        )
        assert (
            cx.verify_evidence(digest, content=content, byte_range=(0, 3)).reason
            == "selector_mismatch"
        )
        wrong = cx.verify_evidence(digest, content=content, lines=1)
        assert wrong.status == "mismatch" and not wrong.selection_matches
        changed = cx.verify_evidence(digest, content=content.replace(b"two", b"TWO"))
        assert changed.status == "mismatch" and not changed.selected_bytes_match
        source.write_bytes(content + b"outside\n")
        with cx.tx(because="Advance head") as tx:
            tx.put(Report(id="other", summary="other"))
        head = cx.coordinate
        drift = cx.verify_evidence(digest, path=source, lines=(2, 3), at=coord.git_oid)
        assert drift.status == "verified" and drift.source_matches is False
        assert drift.coordinate == coord and cx.coordinate == head != coord
        assert cx.at(coord).verify_evidence(digest, path=source) == drift
        assert cx.verify_evidence("demo.report/whole", path=source).status == "mismatch"

        for status, reason in (("restricted", "body_restricted"), ("unavailable", "body_erased")):
            read = CaptureRead(
                coordinate=head,
                capture_digest=digest,
                status=status,
                reason=reason,
                notice=BodyRestricted(capture_digests=(digest,))
                if status == "restricted"
                else None,
            )
            monkeypatch.setattr(cx._client, "read_capture", lambda *args, result=read: result)
            # No local path lookup or selector disclosure when access is withheld.
            hidden = cx.verify_evidence(digest, path="absent.txt")
            assert hidden.status == status and hidden.reason == reason
            assert (
                hidden.source_content_digest
                is hidden.selected_bytes_digest
                is hidden.byte_range
                is None
            )
    finally:
        gen.close()
