"""Core 0.8 W4B tests for ``dev.roadmap_item/sdk-next-delta``.

Verifies incremental ``cx.next(since_result_digest=..., limit=..., cursor=...)``
end-to-end against a real Cruxible HTTP daemon and checks direct CLI-vs-SDK parity:
- Additions, removals, and unchanged incremental deltas
- Multi-page continuations (``limit``, ``cursor``, ``next_cursor``, ``truncated``)
- Explicit handling and refusal when a prior ``since_result_digest`` is unavailable
  (unknown, evicted, malformed, or evicted mid-pagination)
- Pinned-session coordinate enforcement (``cx.at(coord).next(...)``)
- Direct CLI ``cruxible next --delta`` vs SDK ``cx.next(since_result_digest=...)`` parity
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import pytest
from click.testing import CliRunner

from cruxible_client import Cruxible, NextDeltaUnavailableError, NextPage, Subject
from cruxible_client.errors import CoreError
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.cli.main import cli
from cruxible_core.service.discovery import next as next_module
from tests.test_server.conftest import _fresh_playbill_http


class WorkItem(Subject):
    kind = "w4b.item"
    status: Literal["open", "done"] | None = None


def _make_world(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, Cruxible, CruxibleClient, str, Path]:
    gen = _fresh_playbill_http(
        tmp_path / "server",
        monkeypatch,
        require_independent_approval=False,
    )
    test_client, instance_id, _reviewer_key = next(gen)
    http_client = CruxibleClient(base_url="http://testserver")
    http_client._client._client = test_client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace = tmp_path / "ws"
    workspace.mkdir()
    fixed_now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    cx = Cruxible._from_client(  # noqa: SLF001
        http_client,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: fixed_now,
    )
    with cx.tx(because="Define W4B next delta test schema") as tx:
        tx.schema(WorkItem)
    return gen, cx, http_client, instance_id, workspace


def _close_world(gen: Any) -> None:
    try:
        next(gen)
    except StopIteration:
        pass


def _await_consumers(cx: Cruxible) -> NextPage:
    deadline = time.monotonic() + 30
    page = cx.next()
    while page.status.consumers.state == "lagging" and time.monotonic() < deadline:
        time.sleep(0.05)
        page = cx.next()
    assert page.status.consumers.state != "lagging", page.status.consumers
    return page


def _seed_items(cx: Cruxible, *item_ids: str) -> None:
    with cx.tx(because=f"Seed {', '.join(item_ids)}") as tx:
        for item_id in item_ids:
            tx.put(WorkItem(id=item_id))


def _add_conflict(cx: Cruxible, item_id: str) -> tuple[str, str]:
    subject = f"w4b.item/{item_id}"
    out = cx.set(
        subject,
        "status",
        "open",
        because=f"Record uncovered status for {item_id}",
    )
    claim_id = out.changes[0].claim
    assert claim_id is not None
    return f"{subject}#status", claim_id


def _resolve_conflict(cx: Cruxible, claim_id: str) -> None:
    cx.retire(claim_id, reason="superseded", because="Resolve uncovered claim")


def test_sdk_next_delta_additions_removals_and_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gen, cx, _http, _iid, _ws = _make_world(tmp_path, monkeypatch)
    try:
        _seed_items(cx, "item-1", "item-2", "item-3")
        s1, c1 = _add_conflict(cx, "item-1")
        s2, _c2 = _add_conflict(cx, "item-2")

        first = _await_consumers(cx)
        assert isinstance(first, NextPage)
        assert first.is_delta is False
        assert first.delta_unavailable is False
        assert first.delta_since is None
        assert first.added == ()
        assert first.removed == ()
        assert first.truncated is False
        assert first.next_cursor is None
        first_by_subject = {item.subject_identity: item.item_id for item in first.items}
        assert s1 in first_by_subject
        assert s2 in first_by_subject

        # No changes -> empty delta with delta_since pinned and identical result_digest.
        unchanged = cx.next(since_result_digest=first.result_digest)
        assert unchanged.is_delta is True
        assert unchanged.delta_unavailable is False
        assert unchanged.delta_since == first.result_digest
        assert unchanged.result_digest == first.result_digest
        assert unchanged.added == ()
        assert unchanged.removed == ()
        assert unchanged.items == ()
        assert "No changes since the requested queue digest." in str(unchanged)

        # Resolve s1 (removes item) and add conflict on s3 (adds item).
        _resolve_conflict(cx, c1)
        s3, _c3 = _add_conflict(cx, "item-3")
        _await_consumers(cx)

        delta = cx.next(since_result_digest=first.result_digest)
        assert delta.is_delta is True
        assert delta.delta_unavailable is False
        assert delta.delta_since == first.result_digest
        assert delta.result_digest != first.result_digest
        assert {item.subject_identity for item in delta.added} == {s3}
        assert delta.added == delta.items
        assert delta.removed == (first_by_subject[s1],)
        assert delta.removed == delta.removed_item_ids
        rendered = str(delta)
        assert "added  " in rendered
        assert f"removed  {first_by_subject[s1]}" in rendered

        # Chaining from delta.result_digest (the whole-queue digest) yields an empty delta.
        chained = cx.next(since_result_digest=delta.result_digest)
        assert chained.is_delta is True
        assert chained.added == ()
        assert chained.removed == ()
        assert chained.result_digest == delta.result_digest
    finally:
        _close_world(gen)


def test_sdk_next_delta_continuation_and_mid_pagination_eviction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gen, cx, _http, _iid, _ws = _make_world(tmp_path, monkeypatch)
    try:
        _seed_items(cx, "base-0", "new-0", "new-1", "new-2")
        s0, c0 = _add_conflict(cx, "base-0")
        baseline = _await_consumers(cx)
        base_item_id = next(item.item_id for item in baseline.items if item.subject_identity == s0)

        # Remove s0 and add 3 new conflicts so the delta spans 3 pages at limit=1.
        _resolve_conflict(cx, c0)
        added_subjects = [_add_conflict(cx, f"new-{i}")[0] for i in range(3)]
        _await_consumers(cx)

        whole_delta = cx.next(since_result_digest=baseline.result_digest)
        assert len(whole_delta.added) == 3
        assert whole_delta.removed == (base_item_id,)

        # Page through the same delta with limit=1.
        page1 = cx.next(since_result_digest=baseline.result_digest, limit=1)
        assert page1.is_delta is True
        assert page1.truncated is True
        assert page1.next_cursor is not None
        assert page1.total_items == 3
        assert len(page1.added) == 1
        assert page1.removed == (base_item_id,)
        assert page1.result_digest == whole_delta.result_digest

        # Conflicting since_result_digest with cursor refuses immediately.
        with pytest.raises(ValueError, match="disagrees with since_result_digest"):
            cx.next(
                since_result_digest="sha256:" + "f" * 64,
                cursor=page1.next_cursor,
                limit=1,
            )

        collected: list[Any] = list(page1.added)
        cursor = page1.next_cursor
        page_count = 1
        while cursor is not None:
            nxt = cx.next(
                since_result_digest=baseline.result_digest,
                cursor=cursor,
                limit=1,
            )
            page_count += 1
            assert nxt.is_delta is True
            assert nxt.delta_since == baseline.result_digest
            assert nxt.result_digest == whole_delta.result_digest
            # Removals are delivered on page 1 only (matching CLI/daemon contract).
            assert nxt.removed == ()
            collected.extend(nxt.added)
            cursor = nxt.next_cursor

        assert page_count == 3
        assert tuple(collected) == whole_delta.added
        assert {item.subject_identity for item in collected} == set(added_subjects)

        # Evicting the delta base mid-pagination refuses loudly instead of shifting offsets.
        with next_module._QUEUE_MEMO_LOCK:  # noqa: SLF001
            for key in [
                k
                for k in next_module._QUEUE_MEMO  # noqa: SLF001
                if k[1] == baseline.result_digest
            ]:
                next_module._QUEUE_MEMO.pop(key)  # noqa: SLF001

        with pytest.raises(CoreError, match="delta base"):
            cx.next(cursor=page1.next_cursor, limit=1)
    finally:
        _close_world(gen)


def test_sdk_next_delta_unavailable_and_malformed_prior_digest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gen, cx, _http, _iid, _ws = _make_world(tmp_path, monkeypatch)
    try:
        _seed_items(cx, "item-a", "item-b")
        s1, _ = _add_conflict(cx, "item-a")
        s2, _ = _add_conflict(cx, "item-b")
        full = _await_consumers(cx)
        unknown_digest = "sha256:" + "0" * 64

        # Malformed digests refuse loudly with actionable repair.
        for bad in ("", "not-a-digest", "a" * 40, "sha256:ZZZZ"):
            with pytest.raises(ValueError, match="sha256:<64 lowercase hex>"):
                cx.next(since_result_digest=bad)

        # Invalid limit refuses loudly.
        for bad_limit in (0, -1, True, 999_999):
            with pytest.raises(ValueError, match="next\\(\\) limit"):
                cx.next(limit=bad_limit)  # type: ignore[arg-type]

        # Default mode ("full"): CLI-equivalent full-queue fallback with explicit metadata,
        # AND accessing .added / .removed raises NextDeltaUnavailableError rather than
        # silently pretending nothing changed.
        fallback = cx.next(since_result_digest=unknown_digest)
        assert fallback.is_delta is False
        assert fallback.delta_unavailable is True
        assert fallback.delta_since is None
        assert fallback.requested_since_result_digest == unknown_digest
        assert fallback.delta_unavailable_reason is not None
        assert unknown_digest in fallback.delta_unavailable_reason
        assert fallback.items == full.items
        assert fallback.result_digest == full.result_digest
        assert {item.subject_identity for item in fallback.items} >= {s1, s2}
        assert "added  " not in str(fallback)
        assert "removed  " not in str(fallback)

        with pytest.raises(NextDeltaUnavailableError) as added_err:
            _ = fallback.added
        assert added_err.value.code == "cruxible.sdk.next_delta_unavailable"
        assert added_err.value.requested_digest == unknown_digest
        assert added_err.value.fallback_page is fallback

        with pytest.raises(NextDeltaUnavailableError):
            _ = fallback.removed

        # Strict mode ("raise"): refuses immediately at call time with fallback_page attached.
        with pytest.raises(NextDeltaUnavailableError) as raised:
            cx.next(since_result_digest=unknown_digest, on_unavailable_delta="raise")
        assert raised.value.requested_digest == unknown_digest
        assert raised.value.fallback_page.items == full.items
        assert raised.value.fallback_page.result_digest == full.result_digest

        # Recover cleanly by polling from fallback.result_digest.
        recovered = cx.next(since_result_digest=fallback.result_digest)
        assert recovered.is_delta is True
        assert recovered.delta_unavailable is False
        assert recovered.added == ()
        assert recovered.removed == ()
    finally:
        _close_world(gen)


def test_sdk_next_delta_preserves_pinned_coordinate_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gen, cx, _http, _iid, _ws = _make_world(tmp_path, monkeypatch)
    try:
        # Generation A: seed 3 items, create 2 uncovered items.
        _seed_items(cx, "pin-a1", "pin-a2", "pin-b3")
        s1, _ = _add_conflict(cx, "pin-a1")
        s2, _ = _add_conflict(cx, "pin-a2")
        full_a = _await_consumers(cx)
        coord_a = cx.coordinate

        # Advance accepted state to generation B by adding a 3rd uncovered item.
        s3, _ = _add_conflict(cx, "pin-b3")
        full_b = _await_consumers(cx)
        coord_b = cx.coordinate
        assert coord_b != coord_a

        # Pinned historical session at coord_a pages strictly at coord_a (never sees s3).
        snap_a = cx.at(coord_a)
        a_page1 = snap_a.next(limit=1)
        assert a_page1.coordinate == coord_a
        assert a_page1.truncated and a_page1.next_cursor is not None
        assert a_page1.total_items == len(full_a.items)

        b_page1 = cx.next(limit=1)
        assert b_page1.coordinate == coord_b
        assert b_page1.total_items == len(full_b.items)
        assert b_page1.total_items == a_page1.total_items + 1
        assert b_page1.next_cursor is not None

        # Pinned session continues at coord_a across all pages and never sees s3 from gen B.
        a_items = list(a_page1.items)
        cursor = a_page1.next_cursor
        while cursor is not None:
            nxt = snap_a.next(cursor=cursor, limit=1)
            assert nxt.coordinate == coord_a
            a_items.extend(nxt.items)
            cursor = nxt.next_cursor
        a_subjects = {item.subject_identity for item in a_items}
        assert {s1, s2} <= a_subjects
        assert s3 not in a_subjects

        a_delta = snap_a.next(since_result_digest=a_page1.result_digest)
        assert a_delta.coordinate == coord_a
        assert a_delta.is_delta is True
        assert a_delta.added == ()
        assert a_delta.removed == ()

        # Passing a cursor minted at coord_b into snap_a refuses with pinned conflict error!
        with pytest.raises(ValueError) as conflict:
            snap_a.next(cursor=b_page1.next_cursor, limit=1)
        msg = str(conflict.value)
        assert coord_a.git_oid in msg
        assert "cx.at(target_coordinate)" in msg
        assert "unpinned client" in msg
    finally:
        _close_world(gen)


def test_sdk_vs_cli_next_delta_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify direct CLI ``cruxible next --delta`` vs SDK ``cx.next(since_result_digest=...)``."""
    gen, cx, http_client, instance_id, workspace = _make_world(tmp_path, monkeypatch)
    fixed_iso = "2026-12-14T12:00:00.000000Z"

    def _claim_handles(page: dict[str, Any]) -> set[str]:
        from cruxible_client.contracts.claim_handles import (
            CLAIM_FULL_RE,
            short_claim_handles_in_text,
        )

        identities = [item["subject_identity"] for item in page["items"]]
        for identity in identities:
            assert identity.startswith("Claim:") and CLAIM_FULL_RE.fullmatch(identity[6:]), identity
        return {short_claim_handles_in_text(identity[6:]) for identity in identities}

    def _run_cli(*extra_args: str) -> dict[str, Any]:
        monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: http_client)
        res = CliRunner().invoke(
            cli,
            [
                "--server-url",
                "http://testserver",
                "--instance-id",
                instance_id,
                "next",
                "--evaluation-time",
                fixed_iso,
                "--workspace-root",
                str(workspace),
                "--json",
                *extra_args,
            ],
        )
        assert res.exit_code == 0, res.output
        return json.loads(res.output)

    try:
        _seed_items(cx, "parity-1", "parity-2", "parity-3", "parity-4")
        _s1, c1 = _add_conflict(cx, "parity-1")
        _add_conflict(cx, "parity-2")
        _await_consumers(cx)

        # 1. Baseline full queue: CLI --json emits full Claim IDs while SDK humanizes slots,
        # and both identify the exact same canonical work items via item_id.
        cli_base = _run_cli()
        sdk_base = cx.next()
        assert c1 in _claim_handles(cli_base)
        assert {i["item_id"] for i in cli_base["items"]} == {i.item_id for i in sdk_base.items}

        # 2. Mutate: resolve parity-1, add conflicts on parity-3 and parity-4.
        _resolve_conflict(cx, c1)
        s3, c3 = _add_conflict(cx, "parity-3")
        s4, c4 = _add_conflict(cx, "parity-4")
        _await_consumers(cx)

        # 3. Delta additions + removals parity.
        cli_delta = _run_cli("--delta", cli_base["result_digest"])
        sdk_delta = cx.next(since_result_digest=sdk_base.result_digest)
        assert cli_delta["delta_since"] == cli_base["result_digest"]
        assert sdk_delta.delta_since == sdk_base.result_digest
        assert _claim_handles(cli_delta) == {c3, c4}
        assert {i.subject_identity for i in sdk_delta.added} == {s3, s4}
        assert {i["item_id"] for i in cli_delta["items"]} == {i.item_id for i in sdk_delta.added}
        assert len(cli_delta.get("removed_item_ids", ())) == 1
        assert len(sdk_delta.removed) == 1
        assert cli_delta["removed_item_ids"] == list(sdk_delta.removed)

        # 4. Continuation pagination parity (limit=1).
        cli_p1 = _run_cli("--delta", cli_base["result_digest"], "--limit", "1")
        cli_p2 = _run_cli(
            "--delta",
            cli_base["result_digest"],
            "--limit",
            "1",
            "--cursor",
            cli_p1["next_cursor"],
        )
        sdk_p1 = cx.next(since_result_digest=sdk_base.result_digest, limit=1)
        assert sdk_p1.next_cursor is not None
        sdk_p2 = cx.next(
            since_result_digest=sdk_base.result_digest,
            limit=1,
            cursor=sdk_p1.next_cursor,
        )
        assert [i["item_id"] for i in [*cli_p1["items"], *cli_p2["items"]]] == [
            i["item_id"] for i in cli_delta["items"]
        ]
        assert [i.item_id for i in [*sdk_p1.added, *sdk_p2.added]] == [
            i.item_id for i in sdk_delta.added
        ]
        assert cli_p2["next_cursor"] is None and sdk_p2.next_cursor is None
        assert cli_p2.get("removed_item_ids", []) == [] and sdk_p2.removed == ()

        # 5. Unavailable prior digest parity: both return the full queue with delta_since=None.
        unknown = "sha256:" + "0" * 64
        cli_miss = _run_cli("--delta", unknown)
        sdk_miss = cx.next(since_result_digest=unknown)
        assert cli_miss["delta_since"] is None and sdk_miss.delta_since is None
        assert sdk_miss.delta_unavailable is True
        assert {i["item_id"] for i in cli_miss["items"]} == {i.item_id for i in sdk_miss.items}
    finally:
        _close_world(gen)


def test_next_unavailable_delta_fallback_preserves_metadata_across_continuation_pages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1 P2 #2: unavailable-delta fallback continuation preserves metadata across every page."""
    gen, cx, _hc, _iid, _ws = _make_world(tmp_path, monkeypatch)
    try:
        _seed_items(cx, "fb-1", "fb-2", "fb-3")
        _add_conflict(cx, "fb-1")
        _add_conflict(cx, "fb-2")
        _add_conflict(cx, "fb-3")
        _await_consumers(cx)

        missing = "sha256:" + "d" * 64

        # Pattern A: caller repeats the original unavailable since_result_digest on every page.
        p1 = cx.next(since_result_digest=missing, limit=1)
        assert p1.delta_unavailable is True
        assert p1.delta_since is None
        assert p1.requested_since_result_digest == missing
        assert p1.delta_unavailable_reason is not None
        assert p1.next_cursor is not None

        # Conflicting digest against fallback cursor refuses loudly.
        with pytest.raises(ValueError, match="disagrees with since_result_digest"):
            cx.next(since_result_digest="sha256:" + "e" * 64, cursor=p1.next_cursor, limit=1)

        collected_repeat = [item.subject_identity for item in p1.items]
        cur = p1.next_cursor
        pages_repeat = 1
        while cur is not None:
            nxt = cx.next(since_result_digest=missing, cursor=cur, limit=1)
            pages_repeat += 1
            assert nxt.delta_unavailable is True
            assert nxt.delta_since is None
            assert nxt.requested_since_result_digest == missing
            assert nxt.delta_unavailable_reason is not None
            collected_repeat.extend(item.subject_identity for item in nxt.items)
            cur = nxt.next_cursor
        assert pages_repeat >= 3
        assert len(set(collected_repeat)) >= 3

        # Pattern B: caller continues with cursor-only (omitting since_result_digest).
        q1 = cx.next(since_result_digest=missing, limit=1)
        assert q1.delta_unavailable is True and q1.next_cursor is not None
        collected_cursor_only = [item.subject_identity for item in q1.items]
        cur2 = q1.next_cursor
        pages_cursor_only = 1
        while cur2 is not None:
            nxt2 = cx.next(cursor=cur2, limit=1)
            pages_cursor_only += 1
            assert nxt2.delta_unavailable is True
            assert nxt2.delta_since is None
            assert nxt2.requested_since_result_digest == missing
            assert nxt2.delta_unavailable_reason is not None
            collected_cursor_only.extend(item.subject_identity for item in nxt2.items)
            cur2 = nxt2.next_cursor
        assert pages_cursor_only == pages_repeat
        assert collected_cursor_only == collected_repeat
    finally:
        _close_world(gen)


def test_next_fallback_cursors_isolate_concurrent_streams_ordinary_pages_and_fresh_clients(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 P2 #3: opaque fallback cursors prevent collisions, leakage, and client-restart loss."""
    gen, cx, http_client, instance_id, workspace = _make_world(tmp_path, monkeypatch)
    try:
        _seed_items(cx, "iso-1", "iso-2", "iso-3")
        _add_conflict(cx, "iso-1")
        _add_conflict(cx, "iso-2")
        _await_consumers(cx)
        coord_a = cx.coordinate

        _add_conflict(cx, "iso-3")
        _await_consumers(cx)
        coord_b = cx.coordinate
        assert coord_b != coord_a

        missing_a = "sha256:" + "a" * 64
        missing_b = "sha256:" + "b" * 64

        # 1. Two concurrent unavailable-digest streams produce distinct opaque fallback cursors.
        pa1 = cx.next(since_result_digest=missing_a, limit=1)
        pb1 = cx.next(since_result_digest=missing_b, limit=1)
        assert pa1.delta_unavailable is True and pb1.delta_unavailable is True
        assert pa1.next_cursor is not None and pb1.next_cursor is not None
        assert pa1.next_cursor != pb1.next_cursor
        assert pa1.next_cursor.startswith("cxnfb1.")
        assert pb1.next_cursor.startswith("cxnfb1.")

        # 2. Ordinary full-queue pagination is NEVER contaminated by fallback streams.
        ord1 = cx.next(limit=1)
        assert ord1.delta_unavailable is False
        assert ord1.next_cursor is not None
        assert not ord1.next_cursor.startswith("cxnfb1.")
        ord2 = cx.next(cursor=ord1.next_cursor, limit=1)
        assert ord2.delta_unavailable is False
        assert ord2.requested_since_result_digest is None
        assert ord2.delta_unavailable_reason is None

        # 3. Interleaved continuation keeps exact requested digest for each stream.
        pb2 = cx.next(cursor=pb1.next_cursor, limit=1)
        pa2 = cx.next(cursor=pa1.next_cursor, limit=1)
        assert pb2.delta_unavailable is True
        assert pb2.requested_since_result_digest == missing_b
        assert pb2.delta_unavailable_reason is not None
        assert missing_b in pb2.delta_unavailable_reason
        assert pa2.delta_unavailable is True
        assert pa2.requested_since_result_digest == missing_a
        assert pa2.delta_unavailable_reason is not None
        assert missing_a in pa2.delta_unavailable_reason

        # 4. A brand-new client instance preserves fallback identity across continuation pages.
        fresh_cx = Cruxible._from_client(  # noqa: SLF001
            http_client,
            instance_id=instance_id,
            workspace=workspace,
        )
        fresh_p2 = fresh_cx.next(cursor=pa1.next_cursor, limit=1)
        assert fresh_p2.delta_unavailable is True
        assert fresh_p2.requested_since_result_digest == missing_a
        assert fresh_p2.delta_unavailable_reason is not None
        assert fresh_p2.next_cursor is not None
        fresh_p3 = fresh_cx.next(
            since_result_digest=missing_a,
            cursor=fresh_p2.next_cursor,
            limit=1,
        )
        assert fresh_p3.delta_unavailable is True
        assert fresh_p3.requested_since_result_digest == missing_a

        # 5. Malformed prefixed fallback cursor refuses loudly.
        with pytest.raises(ValueError, match="invalid next fallback continuation cursor"):
            fresh_cx.next(cursor="cxnfb1.not-valid-base64!!!", limit=1)

        # 6. Pinned session still enforces coordinate binding on unwrapped fallback cursors!
        snap_a = cx.at(coord_a)
        with pytest.raises(ValueError) as pin_conflict:
            snap_a.next(cursor=pa1.next_cursor, limit=1)
        assert coord_a.git_oid in str(pin_conflict.value)
    finally:
        _close_world(gen)


def test_next_second_poll_skips_workspace_only_on_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_client.authoring import sdk, workspace

    gen, cx, _, _, _ = _make_world(tmp_path, monkeypatch)
    try:
        scans = []
        scan = sdk.observe_next_workspace_with_coverage
        roots = workspace._quick_local_root_aliases
        aliases = []

        def observed(*args: Any, **kwargs: Any) -> Any:
            scans.append(1)
            return scan(*args, **kwargs)

        def counted(root: Path) -> dict[str, Path]:
            aliases.append(root)
            return roots(root)

        monkeypatch.setattr(sdk, "observe_next_workspace_with_coverage", observed)
        monkeypatch.setattr(workspace, "_quick_local_root_aliases", counted)
        first = cx.next()
        second = cx.next(skip_workspace_scan=True)
        assert first.coordinate == second.coordinate
        assert len(scans) == len(aliases) == 1
        cx.next()
        assert len(scans) == len(aliases) == 2
    finally:
        _close_world(gen)


def test_next_delta_with_skip_workspace_scan_does_not_report_false_removals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_client import cite

    gen, cx, _, _, ws = _make_world(tmp_path, monkeypatch)
    try:
        _seed_items(cx, "item-uncovered")
        doc = ws / "spec.md"
        doc.write_text("status: open\n", encoding="utf-8")
        with cx.tx(because="Cite workspace file so drift produces a workspace finding.") as tx:
            tx.put(WorkItem(id="item-cited", status="open"), cite=cite(doc, lines=(1, 1)))
        uncovered_slot, _ = _add_conflict(cx, "item-uncovered")
        # Modify the cited file on disk so workspace scanning reports drift.
        doc.write_text("status: changed\n", encoding="utf-8")

        full = _await_consumers(cx)
        assert "workspace_sources" in full.observed_domains
        workspace_rows = [
            row for row in full.items if row.reason in {"citation_drifted", "document_modified"}
        ]
        assert workspace_rows, [row.reason for row in full.items]
        assert any(row.subject_identity == uncovered_slot for row in full.items)

        # Narrowing from a workspace-scanned poll to skip_workspace_scan=True must NOT
        # fabricate removals for still-unresolved workspace findings.
        skipped = cx.next(
            since_result_digest=full.result_digest,
            skip_workspace_scan=True,
        )
        assert skipped.is_delta is False
        assert skipped.delta_unavailable is True
        assert skipped.delta_since is None
        assert skipped.removed_item_ids == ()
        assert "workspace_sources" in skipped.unobserved_domains
        assert any(row.subject_identity == uncovered_slot for row in skipped.items)

        # Same-scope skip_workspace_scan=True polling still gets an incremental delta.
        skipped_delta = cx.next(
            since_result_digest=skipped.result_digest,
            skip_workspace_scan=True,
        )
        assert skipped_delta.is_delta is True
        assert skipped_delta.delta_unavailable is False
        assert skipped_delta.added == ()
        assert skipped_delta.removed == ()

        # Widening back to full workspace scan also misses cleanly rather than diffing scopes.
        widened = cx.next(since_result_digest=skipped.result_digest)
        assert widened.is_delta is False
        assert widened.delta_unavailable is True
        assert widened.removed_item_ids == ()
        assert any(row.reason in {"citation_drifted", "document_modified"} for row in widened.items)
    finally:
        _close_world(gen)


def test_next_delta_scope_isolates_expiring_within_and_observation_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_client import cite
    from cruxible_client.contracts.captures import CanonicalDuration
    from cruxible_core.coverage.contracts import CoverageAccessProfile
    from cruxible_core.runtime.playbill_manager import get_playbill_manager
    from cruxible_core.service.discovery.next import (
        NextRequest,
        NextWorkspaceObservation,
        service_playbill_next,
    )

    gen, cx, _, iid, ws = _make_world(tmp_path, monkeypatch)
    try:
        doc = ws / "policy.md"
        doc.write_text("status: open\n", encoding="utf-8")
        with cx.tx(because="Cite a file so source_observations surfaces citation rows.") as tx:
            tx.put(WorkItem(id="scoped-item", status="open"), cite=cite(doc, lines=(1, 1)))
        instance = get_playbill_manager().get(iid)
        now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
        profile = CoverageAccessProfile(profile_id="fleet")

        # 1. Narrowing expiring_within misses the delta memo cleanly (no fabricated removals).
        wide = service_playbill_next(
            instance,
            request=NextRequest(
                evaluation_time=now,
                access_profile=profile,
                expiring_within=CanonicalDuration(microseconds=30 * 86_400 * 1_000_000),
            ),
        )
        narrow = service_playbill_next(
            instance,
            request=NextRequest(
                evaluation_time=now,
                access_profile=profile,
                expiring_within=CanonicalDuration(microseconds=7 * 86_400 * 1_000_000),
                since_result_digest=wide.result_digest,
            ),
        )
        assert narrow.delta_since is None
        assert narrow.removed_item_ids == ()

        # 2. Switching from source_observations=() to drift_observations=() misses cleanly
        # instead of reporting still-unobserved citation findings in removed_item_ids.
        src_obs = NextWorkspaceObservation(source_observations=())
        drift_obs = NextWorkspaceObservation(drift_observations=())
        src_full = service_playbill_next(
            instance,
            request=NextRequest(
                evaluation_time=now,
                access_profile=profile,
                workspace_observation=src_obs,
            ),
        )
        assert any(row.reason == "citation_source_unobserved" for row in src_full.items)

        same_mode_delta = service_playbill_next(
            instance,
            request=NextRequest(
                evaluation_time=now,
                access_profile=profile,
                workspace_observation=src_obs,
                since_result_digest=src_full.result_digest,
            ),
        )
        assert same_mode_delta.delta_since == src_full.result_digest
        assert same_mode_delta.items == ()
        assert same_mode_delta.removed_item_ids == ()

        switched = service_playbill_next(
            instance,
            request=NextRequest(
                evaluation_time=now,
                access_profile=profile,
                workspace_observation=drift_obs,
                since_result_digest=src_full.result_digest,
            ),
        )
        assert switched.delta_since is None
        assert switched.removed_item_ids == ()
    finally:
        _close_world(gen)
