"""Tests for floor .ignore restriction, raw .txt sidecars, 2048 cutoff + upgrade compat,
`cruxible get --raw`, and `GetSubjectCard.next` preserving `--at`.
"""

from __future__ import annotations

import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from cruxible_client.authoring.workspace import write_projection_index
from cruxible_client.contracts.get_reads import (
    GetBody,
    GetCoordinate,
    GetEvidence,
    GetRequest,
    GetResult,
    GetSubjectCard,
    GetSubjectClaim,
)
from cruxible_client.contracts.line_inbox import InboxListEntry
from cruxible_client.contracts.read_values import (
    GET_SUMMARY_TEXT_MAX_CHARS,
    TruncatedText,
    WholeValueRead,
    summary_value,
)
from cruxible_core.cli.main import cli
from cruxible_core.service.discovery.get import service_playbill_get
from cruxible_core.service.floor.floor_content import FLOOR_README
from cruxible_core.service.floor.floor_current import SubjectPart, stamped
from cruxible_core.storage.cas import BodyAccessContext


def test_raw_txt_sidecars_have_no_comment_header_and_readme_documents_them() -> None:
    raw_value = '{"key": "value"}\nline two\n'
    part = SubjectPart(
        ref="decision/d04",
        kind="decision",
        body="ruling: {full_text: d04.ruling.txt, bytes: 26, lines: 3}  # CLM-1\n",
        header_extra="",
        texts=(("d04.ruling.txt", "field=ruling  CLM-1", raw_value),),
    )
    files = stamped(part, changed_at=7)
    assert files["current/decision/d04.yaml"].startswith(
        b"# decision/d04  kind=decision  changed gen 7\n"
    )
    # Raw sidecar contains the exact UTF-8 bytes without a `#` header line.
    assert files["current/decision/d04.ruling.txt"] == raw_value.encode("utf-8")
    assert not files["current/decision/d04.ruling.txt"].startswith(b"# ")

    # FLOOR_README documents both raw sidecars and `.ignore`.
    assert "no `#` comment header" in FLOOR_README
    assert ".ignore" in FLOOR_README
    assert "*.yaml" in FLOOR_README
    assert "checksums.json" in FLOOR_README
    assert "changes/*.json" in FLOOR_README


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep is not installed")
def test_floor_ignore_works_outside_git_repo_too(tmp_path: Path) -> None:
    """Even without `.git`, `.ignore` limits ripgrep to *.yaml, INDEX, and README.md."""

    floor = tmp_path / ".cruxible" / "floor"
    current = floor / "current" / "decision"
    changes = floor / "changes"
    current.mkdir(parents=True)
    changes.mkdir(parents=True)
    (current / "d04.yaml").write_text("title: alpha\n", encoding="utf-8")
    (current / "d04.body.txt").write_text("alpha raw\n", encoding="utf-8")
    (current / "INDEX").write_text("decision/d04\talpha\t-\n", encoding="utf-8")
    (floor / "README.md").write_text("# Floor\n", encoding="utf-8")
    (floor / "checksums.json").write_text('{"alpha": 1}\n', encoding="utf-8")
    (changes / "00000000000000000001.json").write_text('{"alpha": 1}\n', encoding="utf-8")
    (changes / "INDEX").write_text("1\t2026-01-01\towner\tdecision/d04\talpha\n", encoding="utf-8")

    write_projection_index(tmp_path)

    listed = subprocess.run(
        ["rg", "--files", ".cruxible/floor"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert listed.returncode == 0, listed.stderr
    files = set(listed.stdout.splitlines())
    assert files == {
        ".cruxible/floor/README.md",
        ".cruxible/floor/changes/INDEX",
        ".cruxible/floor/current/decision/INDEX",
        ".cruxible/floor/current/decision/d04.yaml",
    }


def test_summary_cutoff_is_2048_and_persisted_600_char_truncated_text_deserializes() -> None:
    """Guardrail: 500 -> 2048 cutoff keeps persisted 501..2048 TruncatedText valid on upgrade."""

    assert GET_SUMMARY_TEXT_MAX_CHARS == 2048
    assert summary_value("a" * 600) == "a" * 600
    assert summary_value("a" * 2048) == "a" * 2048
    cut = summary_value("a" * 2049)
    assert isinstance(cut, TruncatedText)
    assert cut.preview == "a" * 2048
    assert cut.length == 2049

    # Persisted 600-char TruncatedText (written under the old 500-char cutoff) deserializes cleanly.
    persisted_payload = {
        "truncated": True,
        "preview": "p" * 500,
        "length": 600,
    }
    restored = TruncatedText.model_validate(persisted_payload)
    assert restored.preview == "p" * 500
    assert restored.length == 600

    # Also verify deserialization inside a persisted line_inbox InboxListEntry payload_preview.
    digest = "sha256:" + "1" * 64
    dedupe_key = "sha256:" + "a" * 64
    sighting = {"run_id": "RUN-1", "posted_at": "2026-10-01T00:00:00Z"}
    inbox_entry = InboxListEntry.model_validate(
        {
            "item": {
                "item_id": "INB-" + "a" * 64,
                "status": "unread",
                "line": "Line:triage",
                "procedure": "Procedure:triage",
                "procedure_artifact_digest": digest,
                "node_id": "ask",
                "occurrences": 1,
                "first_sighting": sighting,
                "recent_sightings": [sighting],
                "dedupe_key": dedupe_key,
                "payload_digest": digest,
                "payload_bytes": 600,
            },
            "payload_preview": persisted_payload,
        }
    )
    assert isinstance(inbox_entry.payload_preview, TruncatedText)
    assert inbox_entry.payload_preview.length == 600

    # Invalid TruncatedText shapes still refuse: length <= 0 or len(preview) >= length.
    with pytest.raises(ValidationError):
        TruncatedText(truncated=True, preview="", length=0)
    with pytest.raises(ValidationError, match="must be shorter than length"):
        TruncatedText(truncated=True, preview="x" * 600, length=600)
    with pytest.raises(ValidationError, match="must be shorter than length"):
        TruncatedText(truncated=True, preview="x" * 601, length=600)


def test_cli_get_raw_prints_untruncated_verbatim_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_multiline = "Line 1\nLine 2\n" + ("long body " * 300)
    seen: list[GetRequest] = []

    class _StubClient:
        def get(self, instance_id: str, *, request: GetRequest) -> GetResult:
            seen.append(request)
            coord = GetCoordinate(git_oid="a" * 12, generation=4)
            now = datetime(2026, 11, 16, tzinfo=UTC)
            if request.detail == "evidence":
                return GetResult(
                    ref="CLM-0123456789ab",
                    kind="claim",
                    detail="evidence",
                    coordinate=coord,
                    evaluation_time=now,
                    evidence=GetEvidence(value=raw_multiline, captures=(), attestations=()),
                )
            if request.detail == "body":
                return GetResult(
                    ref="Document:design",
                    kind="document",
                    detail="body",
                    coordinate=coord,
                    evaluation_time=now,
                    body=GetBody(
                        document="Document:design",
                        body_digest="sha256:" + "b" * 64,
                        media_type="text/markdown",
                        size=len(raw_multiline.encode("utf-8")),
                        text=raw_multiline,
                    ),
                )
            return GetResult(
                ref="decision/d04",
                kind="subject",
                detail="summary",
                coordinate=coord,
                evaluation_time=now,
                card=GetSubjectCard(
                    subject="decision/d04",
                    kind="decision",
                    lifecycle="live",
                    incoming_count=0,
                    claims=(
                        GetSubjectClaim(
                            predicate="ruling",
                            claim="CLM-0123456789ab",
                            value=TruncatedText(
                                truncated=True,
                                preview=raw_multiline[:2048],
                                length=len(raw_multiline),
                                read_whole=WholeValueRead(ref="CLM-0123456789ab", at="a" * 40),
                            ),
                            flags=(),
                        ),
                    ),
                ),
            )

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: _StubClient())
    base = ["--server-url", "https://raw.invalid", "--instance-id", "inst"]
    runner = CliRunner()

    # 1. Claim ref -> 1 evidence read, verbatim multi-line output.
    res_claim = runner.invoke(cli, [*base, "get", "CLM-0123456789ab", "--raw"])
    assert res_claim.exit_code == 0, res_claim.output
    assert res_claim.stdout == raw_multiline
    assert seen[-1].detail == "evidence"

    # 2. Subject slot ref -> 1 evidence read, verbatim multi-line output.
    res_slot = runner.invoke(cli, [*base, "get", "decision/d04#ruling", "--raw"])
    assert res_slot.exit_code == 0, res_slot.output
    assert res_slot.stdout == raw_multiline
    assert seen[-1].detail == "evidence"

    # 3. Document ref -> 1 body read, verbatim output.
    res_doc = runner.invoke(cli, [*base, "get", "Document:design", "--raw"])
    assert res_doc.exit_code == 0, res_doc.output
    assert res_doc.stdout == raw_multiline
    assert seen[-1].detail == "body"

    # 4. Subject card with TruncatedText expands whole via read_whole.
    res_subj = runner.invoke(cli, [*base, "get", "decision/d04", "--raw"])
    assert res_subj.exit_code == 0, res_subj.output
    assert res_subj.stdout == raw_multiline

    # 5. Incompatible flag combinations refuse cleanly.
    assert runner.invoke(cli, [*base, "get", "CLM-0123456789ab", "--raw", "--json"]).exit_code == 2
    assert (
        runner.invoke(
            cli, [*base, "get", "CLM-0123456789ab", "--raw", "--detail", "history"]
        ).exit_code
        == 2
    )


def test_historical_subject_card_next_commands_preserve_at_pin(tmp_path: Path) -> None:
    """`get <subject> --at <oid>` threads `at=pinned` into every GetSubjectCard.next command."""

    from tests.core_support._write_support import KIND, seed_write_surface
    from tests.test_floor.test_floor_current import _set, _write

    instance, _owner = seed_write_surface(tmp_path)
    wi1 = f"{KIND}/wi-1"
    _write(instance, _set(wi1, "status", "ready"))
    first_coord = instance.accepted_coordinate()
    _write(instance, _set(wi1, "status", "done"))
    access = BodyAccessContext(principal_id="owner", can_read_body=True)

    # CLI historical card pins `--at <git_oid>` on every follow-up command.
    cli_hist = service_playbill_get(
        instance,
        request=GetRequest(ref=wi1, at=first_coord.git_oid, surface="cli"),
        access=access,
    )
    assert isinstance(cli_hist.card, GetSubjectCard)
    assert cli_hist.card.next
    assert all(f"--at {first_coord.git_oid}" in cmd for cmd in cli_hist.card.next), (
        cli_hist.card.next
    )

    # MCP historical card pins `at="<git_oid>"`.
    mcp_hist = service_playbill_get(
        instance,
        request=GetRequest(ref=wi1, at=first_coord.git_oid, surface="mcp"),
        access=access,
    )
    assert isinstance(mcp_hist.card, GetSubjectCard)
    assert mcp_hist.card.next
    assert all(f'at="{first_coord.git_oid}"' in cmd for cmd in mcp_hist.card.next), (
        mcp_hist.card.next
    )

    # SDK historical card pins via `cx.at(...)`.
    sdk_hist = service_playbill_get(
        instance,
        request=GetRequest(ref=wi1, at=first_coord.git_oid, surface="sdk"),
        access=access,
    )
    assert isinstance(sdk_hist.card, GetSubjectCard)
    assert sdk_hist.card.next
    assert all(first_coord.git_oid in cmd for cmd in sdk_hist.card.next), sdk_hist.card.next

    # Unpinned head read omits `--at`.
    cli_head = service_playbill_get(
        instance,
        request=GetRequest(ref=wi1, surface="cli"),
        access=access,
    )
    assert isinstance(cli_head.card, GetSubjectCard)
    assert all("--at " not in cmd for cmd in cli_head.card.next)


def test_cli_get_raw_reads_large_document_past_64kib_in_ranges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`cruxible get Document:... --raw` reads large bodies using coordinate-pinned ranges."""

    from cruxible_client.contracts.get_reads import GET_BODY_RANGE_MAX_BYTES, ByteRange
    from cruxible_core.cli.main import cli

    big_text = ("0123456789abcdef" * (GET_BODY_RANGE_MAX_BYTES // 16)) + "X"
    assert len(big_text.encode("utf-8")) == GET_BODY_RANGE_MAX_BYTES + 1
    big_bytes = big_text.encode("utf-8")
    now = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    coord = GetCoordinate(git_oid="b" * 12, generation=9)
    seen: list[GetRequest] = []

    class _LargeDocClient:
        def get(self, instance_id: str, *, request: GetRequest) -> GetResult:
            seen.append(request)
            assert request.detail == "body"
            assert request.range is not None, "unbounded body request would hit body_too_large"
            start = request.range.start
            end = min(request.range.end, len(big_bytes))
            return GetResult(
                ref="Document:large",
                kind="document",
                detail="body",
                coordinate=coord,
                evaluation_time=now,
                body=GetBody(
                    document="Document:large",
                    media_type="text/plain",
                    body_digest="sha256:" + "d" * 64,
                    size=len(big_bytes),
                    range=ByteRange(start=start, end=end),
                    text=big_bytes[start:end].decode("utf-8"),
                ),
            )

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: _LargeDocClient())
    runner = CliRunner()
    res = runner.invoke(
        cli,
        [
            "--server-url",
            "https://raw.invalid",
            "--instance-id",
            "inst",
            "get",
            "Document:large",
            "--raw",
        ],
    )
    assert res.exit_code == 0, res.output
    assert res.stdout == big_text
    assert len(seen) == 2
    assert seen[0].range == ByteRange(start=0, end=GET_BODY_RANGE_MAX_BYTES)
    assert seen[1].range == ByteRange(
        start=GET_BODY_RANGE_MAX_BYTES, end=GET_BODY_RANGE_MAX_BYTES + 1
    )
    assert seen[1].at == coord.git_oid
