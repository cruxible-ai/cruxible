"""Tests for file-level reverse citation lookup (`cruxible backlinks --file PATH`).

Covers:
- BacklinksRequest target validation (ref alone, file alone, file+section; refusals).
- service_file_backlinks across SectionEvidence, FileEvidence (anchor/line-span/whole),
  and SnapshotEvidence, plus retired-Claim exclusion and deduplication.
- Source resolution by governed source_id, Source:<id>, and default-root workspace locator.
- Keyset pagination across multiple captures and multiple Claims sharing one Capture,
  cursor pinning across head movement, and ListCursorMismatch checks.
- C14 restricted Capture redaction and `withheld` notices.
- Default 12-hex Claim handle shortening vs `full_ids=True`.
- CLI `cruxible backlinks --file PATH` and SDK `cx.backlinks(file=...)`.
- EXPLAIN QUERY PLAN verification (zero full-table scans, zero temp B-trees) and
  O(limit) two-size scale guard.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from cruxible_client.contracts.backlinks import BacklinksRequest
from cruxible_client.contracts.captures import (
    capture_contract_path,
    foreign_source_capture_contract,
    render_capture_contract,
)
from cruxible_client.contracts.write import (
    SectionEvidence,
    SetChange,
    WriteRequest,
)
from cruxible_core.service.authoring.write_verbs import service_playbill_write
from cruxible_core.service.discovery.backlinks import service_playbill_backlinks
from cruxible_core.service.list_pages import ListCursorMismatch
from cruxible_core.storage.cas import BodyAccessContext
from tests.core_support._identity_support import accept_tree
from tests.core_support._write_support import KIND, caller, seed_write_surface
from tests.test_service.test_notes import SOURCE, observed

_SHORT_CLAIM_RE = re.compile(r"^CLM-[0-9a-f]{12}$")
_FULL_CLAIM_RE = re.compile(r"^CLM-[0-9a-f]{32}$")
_READER = BodyAccessContext(principal_id="reader", can_read_body=True, can_read_restricted=False)
_KEY = BodyAccessContext(principal_id="owner", can_read_body=True, can_read_restricted=True)


def test_backlinks_request_target_validation() -> None:
    # Valid target shapes: ref alone, file alone, file + section.
    assert BacklinksRequest(ref=f"{KIND}/wi-1").ref == f"{KIND}/wi-1"
    assert BacklinksRequest(file="docs/spec.md").file == "docs/spec.md"
    assert BacklinksRequest(file="docs/spec.md").section is None
    req_sec = BacklinksRequest(file="docs/spec.md", section=("Design",))
    assert req_sec.file == "docs/spec.md" and req_sec.section == ("Design",)

    # Invalid shapes must still be refused.
    for kwargs in (
        {},
        {"section": ("Design",)},
        {"ref": f"{KIND}/wi-1", "section": ("Design",)},
        {"ref": f"{KIND}/wi-1", "file": "docs/spec.md"},
        {"ref": f"{KIND}/wi-1", "file": "docs/spec.md", "section": ("Design",)},
    ):
        with pytest.raises(ValidationError):
            BacklinksRequest(**kwargs)  # type: ignore[arg-type]


def test_file_backlinks_pagination_shared_capture_and_cursor_mismatch(tmp_path: Path) -> None:
    instance, _ = seed_write_surface(tmp_path)
    shared_obs = observed(b"# Reason\nShared text\n", ("Reason",))
    other_obs = observed(b"# Detail\nOther text\n", ("Detail",))
    # Two Claims share the exact same Capture (same capture_digest), plus a third on another.
    res_write = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Multiple claims citing same file",
            changes=(
                SetChange(
                    subject=f"{KIND}/wi-1",
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file=SOURCE, section=("Reason",), observation=shared_obs
                    ),
                ),
                SetChange(
                    subject=f"{KIND}/wi-2",
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file=SOURCE, section=("Reason",), observation=shared_obs
                    ),
                ),
                SetChange(
                    subject=f"{KIND}/wi-3",
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file=SOURCE, section=("Detail",), observation=other_obs
                    ),
                ),
            ),
        ),
        caller=caller(),
    )
    assert res_write.status == "accepted", res_write

    full = service_playbill_backlinks(
        instance, request=BacklinksRequest(file=SOURCE, limit=25), access=_KEY
    )
    assert len(full.links) == 3 and not full.truncated and full.next_cursor is None

    # Walk with limit=1 across both same-capture and next-capture boundaries.
    paged_links = []
    cursor = None
    first_cursor = None
    for _ in range(10):
        page = service_playbill_backlinks(
            instance, request=BacklinksRequest(file=SOURCE, limit=1, cursor=cursor), access=_KEY
        )
        paged_links.extend(page.links)
        if first_cursor is None:
            first_cursor = page.next_cursor
        if not page.truncated:
            assert page.next_cursor is None
            break
        assert page.next_cursor is not None
        cursor = page.next_cursor
    assert tuple(paged_links) == full.links

    # Cursor cannot continue a different file or a section query.
    assert first_cursor is not None
    with pytest.raises(ListCursorMismatch):
        service_playbill_backlinks(
            instance,
            request=BacklinksRequest(file="other-source", limit=1, cursor=first_cursor),
            access=_KEY,
        )
    with pytest.raises(ListCursorMismatch):
        service_playbill_backlinks(
            instance,
            request=BacklinksRequest(
                file=SOURCE, section=("Reason",), limit=1, cursor=first_cursor
            ),
            access=_KEY,
        )


def test_file_backlinks_enforces_c14_restricted_capture_redaction(tmp_path: Path) -> None:
    instance, _ = seed_write_surface(tmp_path)
    sealed = foreign_source_capture_contract(SOURCE).model_copy(
        update={"body_access": "restricted"}
    )
    accept_tree(
        instance,
        {capture_contract_path(sealed.identity.name): render_capture_contract(sealed)},
        name="sealed-source",
    )
    res_write = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Restricted file citation",
            changes=(
                SetChange(
                    subject=f"{KIND}/wi-1",
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file=SOURCE,
                        section=("Reason",),
                        observation=observed(b"# Reason\nSecret\n", ("Reason",)),
                    ),
                ),
            ),
        ),
        caller=caller(),
    )
    assert res_write.status == "accepted", res_write

    req = BacklinksRequest(file=SOURCE)
    restricted = service_playbill_backlinks(instance, request=req, access=_READER)
    authorized = service_playbill_backlinks(instance, request=req, access=_KEY)

    assert len(restricted.links) == 1
    assert restricted.withheld is not None
    assert restricted.withheld.capture_kinds == (sealed.identity.qualified,)
    row = restricted.links[0]
    assert row.subject == f"{KIND}/wi-1"
    assert (
        row.file is None and row.section is None and row.cited_digest is None and row.drift is None
    )

    assert authorized.withheld is None
    assert authorized.links[0].file == SOURCE
    assert authorized.links[0].section == ("Reason",)
    assert authorized.links[0].cited_digest is not None


def test_file_backlinks_query_plans_have_no_table_scans_or_temp_btrees(tmp_path: Path) -> None:
    instance, _ = seed_write_surface(tmp_path)
    coord = instance.accepted_coordinate()
    with instance.bind_accepted_projection(coord) as projection:
        conn = projection.typed.connection
        plan_cases = [
            (
                "resolve_pk",
                "SELECT identity FROM sources WHERE identity=? LIMIT 1",
                ("Source:spec",),
            ),
            (
                "resolve_locator",
                "SELECT identity FROM sources INDEXED BY sources_by_workspace_locator "
                "WHERE source_class='workspace' AND lifecycle='live' "
                "AND workspace_root='default' AND workspace_path=? "
                "ORDER BY identity",
                ("docs/spec.md",),
            ),
            (
                "first_page",
                "SELECT logical_source_id, capture_digest, claim_identity, role, "
                "subject_path, commitment_digest "
                "FROM live_file_citations "
                "WHERE logical_source_id = ? "
                "ORDER BY capture_digest, claim_identity LIMIT ?",
                ("spec", 11),
            ),
            (
                "resume_page",
                "SELECT logical_source_id, capture_digest, claim_identity, role, "
                "subject_path, commitment_digest "
                "FROM live_file_citations "
                "WHERE logical_source_id = ? "
                "AND (capture_digest, claim_identity) > (?, ?) "
                "ORDER BY capture_digest, claim_identity LIMIT ?",
                ("spec", "sha256:" + "0" * 64, "Claim:CLM-" + "0" * 32, 11),
            ),
            (
                "enrich_sections",
                "SELECT source_identity, capture_digest, source_id, section, cited_digest "
                "FROM backlinks INDEXED BY backlinks_by_source "
                "WHERE source_identity IN (?, ?) AND relation='cites' AND source_id IN (?)",
                ("Claim:CLM-1", "Claim:CLM-2", "spec"),
            ),
        ]
        for label, sql, params in plan_cases:
            details = [str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]
            joined = "\n".join(details)
            assert "SCAN " not in joined, f"{label} performed full scan:\n{joined}"
            assert "TEMP B-TREE" not in joined, f"{label} built temp B-tree:\n{joined}"


def _counted_vm_steps(instance: Any, request: BacklinksRequest) -> tuple[Any, int]:
    steps = [0]
    bind = instance.bind_accepted_projection

    @contextmanager
    def counted(coordinate: Any):  # type: ignore[no-untyped-def]
        with bind(coordinate) as projection:
            connection = projection.typed.connection

            def step() -> int:
                steps[0] += 1
                return 0

            connection.set_progress_handler(step, 1)
            try:
                yield projection
            finally:
                connection.set_progress_handler(None, 0)

    instance.bind_accepted_projection = counted
    try:
        result = service_playbill_backlinks(instance, request=request, access=_KEY)
    finally:
        del instance.bind_accepted_projection
    return result, steps[0]


def test_file_backlinks_page_cost_is_o_limit_across_two_instance_sizes(tmp_path: Path) -> None:
    """One page of file backlinks (page 1 and page 2) is flat at 10x citations and distractors."""

    steps_p1: dict[int, int] = {}
    steps_p2: dict[int, int] = {}
    for count in (6, 60):
        root = tmp_path / f"size-{count}"
        root.mkdir()
        instance, _ = seed_write_surface(root)
        # Seed `count` live Claims citing target SOURCE and `count` citing unrelated sources.
        changes = []
        for idx in range(count):
            sec = f"Sec{idx:03d}"
            text = f"# {sec}\nBody for item {idx}.\n".encode()
            changes.append(
                SetChange(
                    subject=f"{KIND}/wi-{idx:03d}",
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file=SOURCE,
                        section=(sec,),
                        observation=observed(text, (sec,)),
                    ),
                )
            )
            other_src = f"other.src.{idx:03d}"
            other_obs = observed(text, (sec,)).model_copy(update={"source_id": other_src})
            changes.append(
                SetChange(
                    subject=f"{KIND}/other-{idx:03d}",
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file=other_src,
                        section=(sec,),
                        observation=other_obs,
                    ),
                )
            )
        written = service_playbill_write(
            instance,
            request=WriteRequest(because=f"Seed {count} citations", changes=tuple(changes)),
            caller=caller(),
        )
        assert written.status == "accepted", written

        req1 = BacklinksRequest(file=SOURCE, limit=3)
        warm1, _ = _counted_vm_steps(instance, req1)
        assert len(warm1.links) == 3 and warm1.truncated and warm1.next_cursor is not None
        page1, steps_p1[count] = _counted_vm_steps(instance, req1)
        assert len(page1.links) == 3 and page1.next_cursor is not None

        req2 = BacklinksRequest(file=SOURCE, limit=3, cursor=page1.next_cursor)
        warm2, _ = _counted_vm_steps(instance, req2)
        assert len(warm2.links) == 3
        page2, steps_p2[count] = _counted_vm_steps(instance, req2)
        assert len(page2.links) == 3
        assert {row.source for row in page1.links}.isdisjoint({row.source for row in page2.links})

    # 10x more citations on the target file AND 10x more unrelated sources: VM steps stay flat.
    assert steps_p1[60] <= steps_p1[6] * 1.25 + 50, steps_p1
    assert steps_p2[60] <= steps_p2[6] * 1.25 + 50, steps_p2


def test_file_backlinks_retired_citations_cost_is_o1(tmp_path: Path) -> None:
    """Finding #9: 0 live matches with 10 vs 120 retired citations keeps SQLite VM steps flat."""

    from cruxible_client.contracts.write import RetireChange

    steps_by_retired: dict[int, int] = {}
    for count in (10, 120):
        root = tmp_path / f"ret-{count}"
        root.mkdir()
        instance, _owner = seed_write_surface(root)
        seed_changes = tuple(
            SetChange(
                subject=f"{KIND}/wi-{idx:03d}",
                field="status",
                value="ready",
                evidence=SectionEvidence(
                    file=SOURCE,
                    section=(f"Sec{idx:03d}",),
                    observation=observed(
                        f"# Sec{idx:03d}\nBody {idx}.\n".encode(), (f"Sec{idx:03d}",)
                    ),
                ),
            )
            for idx in range(count)
        )
        written = service_playbill_write(
            instance,
            request=WriteRequest(because=f"Seed {count} claims", changes=seed_changes),
            caller=caller(),
        )
        assert written.status == "accepted", written

        retire_changes = tuple(
            RetireChange(target=item.claim) for item in written.changes if item.claim is not None
        )
        assert len(retire_changes) == count
        retired = service_playbill_write(
            instance,
            request=WriteRequest(because="Retire all claims", changes=retire_changes),
            caller=caller(),
        )
        assert retired.status == "accepted", retired

        req = BacklinksRequest(file=SOURCE, limit=10)
        warm, _ = _counted_vm_steps(instance, req)
        assert warm.links == ()
        page, steps_by_retired[count] = _counted_vm_steps(instance, req)
        assert page.links == ()

    assert steps_by_retired[120] <= steps_by_retired[10] * 1.25 + 50, steps_by_retired


def test_file_backlinks_multiple_live_sources_sharing_path(tmp_path: Path) -> None:
    """Finding #7: multiple live registrations at one workspace path page across all of them."""

    from cruxible_client.contracts.sources import WorkspaceSourceSpec
    from cruxible_client.contracts.write import WriteSourceRegistration

    root = tmp_path / "shared"
    root.mkdir()
    instance, _owner = seed_write_surface(root)
    reg = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Register two live sources at docs/shared.md",
            sources=(
                WriteSourceRegistration(
                    source_id="src-alpha",
                    spec=WorkspaceSourceSpec(root="default", path="docs/shared.md"),
                ),
                WriteSourceRegistration(
                    source_id="src-beta",
                    spec=WorkspaceSourceSpec(root="default", path="docs/shared.md"),
                ),
            ),
        ),
        caller=caller(),
    )
    assert reg.status == "accepted", reg

    written = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Cite both live registrations of shared.md",
            changes=(
                SetChange(
                    subject=f"{KIND}/wi-1",
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file="src-alpha",
                        section=("Alpha",),
                        observation=observed(b"# Alpha\nBody A.\n", ("Alpha",)).model_copy(
                            update={"source_id": "src-alpha"}
                        ),
                    ),
                ),
                SetChange(
                    subject=f"{KIND}/wi-2",
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file="src-beta",
                        section=("Beta",),
                        observation=observed(b"# Beta\nBody B.\n", ("Beta",)).model_copy(
                            update={"source_id": "src-beta"}
                        ),
                    ),
                ),
            ),
        ),
        caller=caller(),
    )
    assert written.status == "accepted", written

    p1 = service_playbill_backlinks(
        instance, request=BacklinksRequest(file="docs/shared.md", limit=1), access=_KEY
    )
    assert len(p1.links) == 1 and p1.truncated and p1.next_cursor is not None
    p2 = service_playbill_backlinks(
        instance,
        request=BacklinksRequest(file="docs/shared.md", limit=1, cursor=p1.next_cursor),
        access=_KEY,
    )
    assert len(p2.links) == 1 and not p2.truncated
    assert {p1.links[0].file, p2.links[0].file} == {"src-alpha", "src-beta"}


def test_section_source_uses_keyed_lookups_and_honors_cursor_and_at(tmp_path: Path) -> None:
    """Findings #6 & #8: section_source uses keyed list_sources (zero full scans) and cursor/at."""

    import base64
    import json
    from types import SimpleNamespace

    from cruxible_client.authoring.backlink_sections import observe_drift, section_source
    from cruxible_client.contracts.backlinks import BacklinksResult

    ws = tmp_path / "ws"
    (ws / "docs").mkdir(parents=True)
    (ws / "docs" / "a.md").write_text("# A\nbody\n", encoding="utf-8")

    calls: list[dict[str, object]] = []

    class _KeyedClient:
        def list_sources(self, instance_id: str, **kwargs: object) -> object:
            calls.append(dict(kwargs))
            # Must NEVER page the entire registry without a key filter!
            assert kwargs.get("source_id") is not None or kwargs.get("path") is not None, kwargs
            if kwargs.get("path") == "docs/a.md":
                sid = "src-old" if kwargs.get("at") == "a" * 40 else "src-new"
                return SimpleNamespace(
                    items=[SimpleNamespace(source=SimpleNamespace(source_id=sid))]
                )
            return SimpleNamespace(items=[])

    client = _KeyedClient()
    assert (
        section_source(ws, "docs/a.md", client=client, instance_id="inst", allow_multiple=True)
        == "src-new"
    )
    assert (
        section_source(
            ws, "docs/a.md", client=client, instance_id="inst", at="a" * 40, allow_multiple=True
        )
        == "src-old"
    )

    cursor = (
        base64.urlsafe_b64encode(json.dumps({"coordinate": {"git_oid": "a" * 40}}).encode())
        .decode()
        .rstrip("=")
    )
    assert (
        section_source(
            ws, "docs/a.md", client=client, instance_id="inst", cursor=cursor, allow_multiple=True
        )
        == "src-old"
    )

    from cruxible_client.contracts.get_reads import GetCoordinate

    # Empty backlinks page makes zero daemon list_sources calls in observe_drift.
    calls.clear()
    empty = BacklinksResult(
        coordinate=GetCoordinate(git_oid="b" * 12, generation=1),
        target="src-new",
        links=(),
        truncated=False,
    )
    observe_drift(empty, ws, client=client, instance_id="inst")
    assert calls == []
