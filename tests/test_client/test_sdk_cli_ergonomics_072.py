"""Tests for core-072-sdk-cli-ergonomics-from-mk5-smoke."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

import cruxible_client
from cruxible_client import Field, Ref, SnapshotEvidence, Subject, ref
from cruxible_client.authoring.sdk import ClaimView, KnowledgeCard, RefKind
from cruxible_client.authoring.sdk_types import CaptureRef, SubjectRef
from cruxible_client.authoring.tx import read_subject
from cruxible_client.contracts import NextItem, NextRepair, NextStatus
from cruxible_client.contracts.get_reads import GetCoordinate, GetResult, GetSubjectCard
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.text_display import next_lines
from cruxible_client.contracts.write import SnapshotEvidence as WriteSnapshotEvidence
from cruxible_core.cli.main import cli
from cruxible_core.mcp.compact_text import _compact_next_detail
from cruxible_core.service.discovery.next import _citation_drift_item, _CitationCommitment

_COORD = AcceptedCoordinate(
    git_oid="a" * 40,
    semantic_root="sha256:" + "1" * 64,
    generation_root="sha256:" + "2" * 64,
    compiler_digest="sha256:" + "3" * 64,
)


class _Item(Subject):
    kind = "smoke.item"
    title: str = Field(description="Title.")


def test_read_subject_refetches_claims_when_alias_resolves_to_canonical_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """read_subject extracts canonical id from SubjectRef.address and re-fetches claims."""

    fetched_paths: list[tuple[tuple[str, ...], Any]] = []
    canonical_path = "subjects/smoke.item/item-canonical-01.json"
    claim_view = ClaimView(
        claim_id="Claim:CLM-0123456789abcdef0123456789abcdef",
        revision=1,
        subject=canonical_path,
        predicate="smoke.item.title",
        qualifier=None,
        role="normative",
        object_kind="literal",
        value="Resolved Title",
        lifecycle_state="live",
        verdict="supported",
        captures=(),
    )

    def _fake_fetch(
        cx: Any, paths: tuple[str, ...], *, at: Any = None
    ) -> tuple[dict[str, Any], Any]:
        fetched_paths.append((paths, at))
        if canonical_path in paths:
            return {canonical_path: [claim_view]}, _COORD
        return {}, _COORD

    monkeypatch.setattr(
        "cruxible_client.authoring.tx._fetch_live_claims_for_subjects",
        _fake_fetch,
    )

    class _FakeCx:
        _instance_id = "inst_test"

        def _read_at(self, at: Any) -> Any:
            return _COORD

        def get(self, ref_text: str, *, at: Any = None) -> Any:
            assert ref_text == "smoke.item/alias-01"
            return SimpleNamespace(
                identity="smoke.item/item-canonical-01",
                coordinate=_COORD,
                ref=SubjectRef(address="smoke.item/item-canonical-01", coordinate=_COORD),
            )

    record = read_subject(_FakeCx(), _Item, "alias-01")  # type: ignore[arg-type]
    assert record.id == "item-canonical-01"
    assert record.title == "Resolved Title"
    assert [paths for paths, _ in fetched_paths] == [
        ("subjects/smoke.item/alias-01.json",),
        (canonical_path,),
    ]


def test_read_subject_does_not_refetch_when_canonical_id_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetched: list[tuple[str, ...]] = []

    def _fake_fetch(
        cx: Any, paths: tuple[str, ...], *, at: Any = None
    ) -> tuple[dict[str, Any], Any]:
        fetched.append(paths)
        return {}, _COORD

    monkeypatch.setattr(
        "cruxible_client.authoring.tx._fetch_live_claims_for_subjects",
        _fake_fetch,
    )

    class _OptItem(Subject):
        kind = "smoke.opt"
        note: str | None = Field(default=None, description="Optional note.")

    class _FakeCx:
        _instance_id = "inst_test"

        def _read_at(self, at: Any) -> Any:
            return _COORD

        def get(self, ref_text: str, *, at: Any = None) -> Any:
            return SimpleNamespace(
                identity="smoke.opt/empty-01",
                coordinate=_COORD,
                ref=SubjectRef(address="smoke.opt/empty-01", coordinate=_COORD),
            )

    record = read_subject(_FakeCx(), _OptItem, "empty-01")  # type: ignore[arg-type]
    assert record.id == "empty-01"
    assert record.note is None
    assert fetched == [("subjects/smoke.opt/empty-01.json",)]


@pytest.mark.parametrize(
    "bad_delta",
    ["12", "abcdef123456", "HEAD~1", "sha256:nothex", "sha256:" + "A" * 64, ""],
)
def test_cli_next_delta_refuses_malformed_values_client_side(
    bad_delta: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = False

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("daemon should not be called for malformed --delta")

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", _boom)
    result = CliRunner().invoke(
        cli,
        [
            "--server-url",
            "https://next.example.test",
            "--instance-id",
            "inst_next",
            "next",
            "--delta",
            bad_delta,
        ],
    )
    assert result.exit_code == 2
    assert not called
    assert "sha256:<64 lowercase hex>" in result.output
    assert "cruxible since" in result.output


def test_ref_slash_hints_cover_all_misuse_shapes() -> None:
    with pytest.raises(
        ValueError, match=r"subject_id must not contain '/'.*Ref\('decision', 'd04'\)"
    ):
        Ref("decision", "decision/d04")

    with pytest.raises(
        ValueError, match=r"subject_id must not contain '/'.*Ref\('smoke.item', 'i1'\)"
    ):
        ref(_Item, "smoke.item/i1")

    with pytest.raises(ValueError, match=r"subject_id must not contain '/'.*Ref\('other/d04'\)"):
        Ref("decision", "other/d04")

    with pytest.raises(ValueError, match=r"first argument already contains '/'"):
        Ref("decision/d04", "extra")

    with pytest.raises(ValueError, match=r"single '/'"):
        Ref("decision/a/b")

    with pytest.raises(ValueError, match=r"separated by '/'"):
        Ref("d04")

    # Valid forms continue to work identically.
    assert Ref("decision/d04") == Ref("decision", "d04")


def test_citation_drifted_includes_and_renders_source_kind() -> None:
    for raw_kind, expected_kind in (("foreign", "workspace"), ("snapshot", "snapshot")):
        commitment = _CitationCommitment(
            citation_id="sha256:" + "a" * 64,
            commitment_digest="sha256:" + "b" * 64,
            byte_length=42,
            claim_identity="Claim:CLM-0123456789ab",
            source_id="docs-guide",
            source_digest="sha256:" + "c" * 64,
            original_start=0,
            original_end=42,
            subject_path="subjects/smoke.item/i1.json",
            predicate="smoke.item.title",
            source_kind=raw_kind,  # type: ignore[arg-type]
        )
        row = _citation_drift_item(commitment, coordinate=_COORD, drift_state="changed")
        assert row.reason == "citation_drifted"
        assert row.detail["source_kind"] == expected_kind

        # Compact MCP detail preserves source_kind.
        compacted = _compact_next_detail(
            row.detail,
            reason="citation_drifted",
            subject_identity=row.subject_identity,
        )
        assert compacted["source_kind"] == expected_kind

        # CLI/SDK text rendering surfaces source kind cleanly.
        next_item = NextItem(
            item_id=row.item_id,
            severity="repair",
            reason="citation_drifted",
            subject_identity=row.subject_identity,
            related_identities=list(row.related_identities),
            detail=dict(row.detail),
            repair=NextRepair(
                operation="cruxible.rebind",
                target=row.subject_identity,
                required_change="rebind_or_retire_drifted_claim",
                command="cruxible rebind CLM-0123456789ab --citation aaaaaaaaaaaa",
            ),
        )
        healthy = NextStatus.model_validate(
            {
                "blocking": False,
                **{
                    key: {"state": "healthy"}
                    for key in (
                        "instance",
                        "floor",
                        "ledger_mirror",
                        "provider_lane",
                        "procedure_catalog",
                        "compiler",
                        "line_dispatch",
                        "consumers",
                        "triggers",
                    )
                },
            }
        )
        rendered = "\n".join(next_lines(status=healthy, items=[next_item]))
        assert f"  source: {expected_kind} docs-guide (changed)" in rendered


def test_knowledge_card_to_dict_and_top_level_snapshot_evidence_export() -> None:
    assert SnapshotEvidence is WriteSnapshotEvidence
    assert "SnapshotEvidence" in cruxible_client.__all__
    assert "SnapshotEvidence" in dir(cruxible_client)

    # 1. Pydantic card payload (GetSubjectCard).
    subject_card = GetSubjectCard(
        subject="smoke.item/i1",
        kind="smoke.item",
        lifecycle="live",
        incoming_count=0,
        claims=(),
    )
    get_result = GetResult(
        ref="smoke.item/i1",
        kind="subject",
        detail="summary",
        card=subject_card,
        coordinate=GetCoordinate(git_oid="a" * 12, generation=5),
        accepted_coordinate=_COORD,
        evaluation_time=datetime(2026, 11, 16, tzinfo=UTC),
    )
    card = KnowledgeCard(RefKind.SUBJECT, "smoke.item/i1", _COORD, subject_card, get_result)
    as_dict = card.to_dict()
    assert as_dict["kind"] == "subject"
    assert as_dict["identity"] == "smoke.item/i1"
    assert as_dict["detail"] == "summary"
    assert as_dict["coordinate"]["git_oid"] == "a" * 40
    assert as_dict["value"]["subject"] == "smoke.item/i1"
    assert json.loads(json.dumps(as_dict)) == as_dict
    assert card.model_dump() == as_dict
    assert card.model_dump(mode="json") == as_dict
    assert card.model_dump(mode="python") == as_dict
    with pytest.raises(ValueError, match="unsupported mode"):
        card.model_dump(mode="yaml")  # type: ignore[arg-type]

    # 2. ClaimView payload.
    view = ClaimView(
        claim_id="Claim:CLM-0123456789ab",
        revision=2,
        subject="subjects/smoke.item/i1.json",
        predicate="smoke.item.title",
        qualifier=None,
        role="normative",
        object_kind="literal",
        value="Hello",
        lifecycle_state="live",
        verdict="supported",
        captures=(
            CaptureRef(
                capture_digest="sha256:" + "d" * 64,
                contract_address="CaptureContract:test.v1",
                coordinate=_COORD,
                citation_role="evidence",
            ),
        ),
    )
    claim_card = KnowledgeCard(RefKind.CLAIM, "CLM-0123456789ab", _COORD, view)
    claim_dict = claim_card.to_dict()
    assert claim_dict["value"]["claim"] == "CLM-0123456789ab"
    assert claim_dict["value"]["value"] == "Hello"
    assert claim_dict["value"]["captures"][0]["handle"] == "CAP-" + "d" * 12
    assert json.loads(json.dumps(claim_dict)) == claim_dict
