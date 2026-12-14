"""Two-size scale guard for ``tx.add_member`` and ``tx.remove_member`` (W3A-1).

Enforces ``dev.law/per-change-cost-invariant-at-scale`` on targeted collection
edits across SMALL (5 members) and LARGE (100 members) collections, measuring
both SDK client work (HTTP calls, serialized payload bytes, Python calls) and
daemon work (``sql_statements``, ``sql_vm_steps``, ``git_blob_reads``,
``cas_body_reads``, ``claim_parses_uncached``, ``canonical_encodes``,
``canonical_digests``) via ``tests/test_scale/_counters.py``.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, CruxibleClient, Field, Ref, Subject
from cruxible_core.governance.keys import generate_client_principal_key
from cruxible_core.runtime import playbill_api
from cruxible_core.runtime.permissions import reset_permissions
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.app import create_app
from cruxible_core.server.credentials import reset_runtime_credential_store
from cruxible_core.server.registry import get_registry, reset_registry
from tests.test_scale import _worlds
from tests.test_scale._counters import (
    counting,
    serialized_payload_bytes,
    trace_sqlite,
)
from tests.test_scale._worlds import settle_advertisement

SMALL = 5
LARGE = 100
RATIO = 1.25


class Reviewer(Subject):
    kind: ClassVar[str] = "scale_cm.reviewer"
    handle: Annotated[str, Field(key=True)]


class PolicyItem(Subject):
    kind: ClassVar[str] = "scale_cm.item"
    tags: list[str] = []
    reviewers: list[Ref[Reviewer]] = []


def _build_collection_world(
    tmp_path: Path,
    *,
    name: str,
    member_count: int,
) -> tuple[TestClient, Cruxible, Path, str]:
    instance_id = f"inst_cm_scale_{name}"
    registered = get_registry().create_governed_instance_with_id(instance_id)
    managed_root = Path(registered.record.location)
    owner = generate_client_principal_key(
        tmp_path / f"{name}-custody",
        principal_id=_worlds.OPERATOR,
        kind="ordinary",
        forbidden_roots=(managed_root,),
    )
    playbill_api.playbill_init(instance_id, principals=(owner.principal,))
    app = create_app()
    http_client = TestClient(app)
    http_client.__enter__()
    # Stop background consumer runner so counting() can install SQLite progress handlers safely.
    get_playbill_manager().consumer_runner.close()
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = http_client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace = tmp_path / f"{name}-ws"
    workspace.mkdir(parents=True, exist_ok=True)
    cx = Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 12, 14, 12, tzinfo=UTC),
    )

    with cx.tx(because=f"Seed {name} collection scale schema") as tx:
        tx.schema(Reviewer, PolicyItem)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    # Seed member_count reviewers + 2 extra reviewers for add_member measurement.
    with cx.tx(because=f"Seed {member_count + 2} reviewers for {name}") as tx:
        for i in range(member_count + 2):
            tx.put(Reviewer(handle=f"rev-{i:04d}"))
        tx.put(PolicyItem(id="item-1"))
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    # Seed member_count tags and member_count reviewers on item-1.
    with cx.tx(because=f"Seed {member_count} tags and reviewers on item-1") as tx:
        for i in range(member_count):
            tx.add_member(Ref(PolicyItem, "item-1"), "tags", f"tag-{i:04d}")
            tx.add_member(
                Ref(PolicyItem, "item-1"),
                "reviewers",
                Ref(Reviewer, f"rev-{i:04d}"),
            )
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    instance = get_playbill_manager().get(instance_id)
    settle_advertisement(instance)
    return http_client, cx, managed_root, instance_id


@pytest.fixture(scope="module")
def scale_worlds(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[dict[str, tuple[TestClient, Cruxible, Path, str]]]:
    root = tmp_path_factory.mktemp("cm-scale")
    state = root / "state"
    clients: list[TestClient] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("CRUXIBLE_STATE_ROOT", str(state))
        for env_name in (
            "CRUXIBLE_SERVER_AUTH",
            "CRUXIBLE_SERVER_TOKEN",
            "CRUXIBLE_MODE",
            "CRUXIBLE_DISABLED_CONSUMERS",
            "CRUXIBLE_CONSUMPTION_RECEIPTS",
        ):
            patch.delenv(env_name, raising=False)
        reset_registry()
        reset_permissions()
        reset_runtime_credential_store()
        get_playbill_manager().clear()
        try:
            with trace_sqlite(state):
                c_small, cx_small, root_small, id_small = _build_collection_world(
                    root, name="small", member_count=SMALL
                )
                clients.append(c_small)
                c_large, cx_large, root_large, id_large = _build_collection_world(
                    root, name="large", member_count=LARGE
                )
                clients.append(c_large)
                yield {
                    "small": (c_small, cx_small, root_small, id_small),
                    "large": (c_large, cx_large, root_large, id_large),
                }
        finally:
            for c in clients:
                c.__exit__(None, None, None)
            get_playbill_manager().clear()
            reset_registry()
            reset_permissions()
            reset_runtime_credential_store()


def _measure_tx(
    http_client: TestClient,
    cx: Cruxible,
    managed_root: Path,
    fn: Any,
) -> tuple[dict[str, int], list[tuple[str, str]], Any]:
    """Run an SDK tx synchronously on the measuring thread so ALL SDK + daemon work is counted."""
    routes: list[tuple[str, str]] = []
    request_bytes = 0
    response_bytes = 0
    orig_send = http_client.send
    orig_write = cx._client.write  # noqa: SLF001

    def _wrapped_send(request: Any, *args: Any, **kwargs: Any) -> Any:
        routes.append((request.method, request.url.path))
        return orig_send(request, *args, **kwargs)

    def _in_process_write(instance_id: str, *, request: Any) -> Any:
        nonlocal request_bytes, response_bytes
        routes.append(("POST", f"/api/v1/{instance_id}/write"))
        request_bytes += serialized_payload_bytes(request)
        outcome = playbill_api.playbill_write(instance_id, request=request)
        response_bytes += serialized_payload_bytes(outcome)
        return outcome

    http_client.send = _wrapped_send  # type: ignore[method-assign]
    cx._client.write = _in_process_write  # type: ignore[method-assign]  # noqa: SLF001
    try:
        with counting(managed_root, count_python_calls=True) as window:
            receipt = fn()
        assert window.unexplained == [], window.unexplained[:5]
        # Guard against silent thread-mismatch zero counts: real daemon work must have run!
        assert window.counts["sql_statements"] > 0, window.counts
        assert window.counts["sql_vm_steps"] > 0, window.counts
        assert window.counts["canonical_digests"] > 0, window.counts
        metrics = {
            **dict(window.counts),
            "http_calls": len(routes),
            "payload_bytes": request_bytes + response_bytes,
            "request_bytes": request_bytes,
            "response_bytes": response_bytes,
        }
        return metrics, routes, receipt
    finally:
        http_client.send = orig_send  # type: ignore[method-assign]
        cx._client.write = orig_write  # type: ignore[method-assign]  # noqa: SLF001


ALL_BOUNDED_COUNTERS: tuple[tuple[str, int], ...] = (
    ("http_calls", 0),
    ("payload_bytes", 256),
    ("sql_statements", 12),
    ("sql_vm_steps", 2048),
    ("git_blob_reads", 4),
    ("cas_body_reads", 2),
    ("claim_parses", 2),
    ("claim_parses_uncached", 2),
    ("canonical_encodes", 32),
    ("canonical_digests", 8),
    ("file_opens", 8),
    ("projection_binds", 2),
    ("git_spawns", 0),
    ("other_spawns", 0),
)


def _assert_bounded_o1(label: str, m_small: dict[str, int], m_large: dict[str, int]) -> None:
    """Assert EVERY counted SDK + daemon metric stays bounded O(1) across SMALL vs LARGE."""
    for counter, slack in ALL_BOUNDED_COUNTERS:
        s_val = m_small.get(counter, 0)
        l_val = m_large.get(counter, 0)
        assert l_val <= s_val * RATIO + slack, (
            f"{label} {counter} grew with collection size: "
            f"small({SMALL})={s_val}, large({LARGE})={l_val} "
            f"(limit={s_val * RATIO + slack})"
        )


def test_remove_member_bounded_o1_work_on_small_vs_large_collections(
    scale_worlds: dict[str, tuple[TestClient, Cruxible, Path, str]],
) -> None:
    """Targeted remove_member does bounded O(1) SDK and daemon work at 5 vs 100 members."""
    c_small, cx_small, root_small, id_small = scale_worlds["small"]
    c_large, cx_large, root_large, id_large = scale_worlds["large"]

    # Record unrelated member Claim identities + revisions before removal to assert zero rewrites.
    small_before = {
        c.value: (c.claim_id, c.revision)
        for c in cx_small.get(PolicyItem, "item-1").claims("tags")
        if c.value != "tag-0002"
    }
    large_before = {
        c.value: (c.claim_id, c.revision)
        for c in cx_large.get(PolicyItem, "item-1").claims("tags")
        if c.value != "tag-0050"
    }

    # 1. Literal string member removal: 5 vs 100 members
    def _remove_small_tag() -> Any:
        with cx_small.tx(because="Remove one tag on small collection") as tx:
            tx.remove_member(Ref(PolicyItem, "item-1"), "tags", "tag-0002", reason="superseded")
        return tx.receipt

    def _remove_large_tag() -> Any:
        with cx_large.tx(because="Remove one tag on large collection") as tx:
            tx.remove_member(Ref(PolicyItem, "item-1"), "tags", "tag-0050", reason="superseded")
        return tx.receipt

    m_small_tag, routes_s_tag, rec_s_tag = _measure_tx(
        c_small, cx_small, root_small, _remove_small_tag
    )
    m_large_tag, routes_l_tag, rec_l_tag = _measure_tx(
        c_large, cx_large, root_large, _remove_large_tag
    )
    assert rec_s_tag.status == "accepted" and rec_s_tag.claims_retired == 1
    assert rec_l_tag.status == "accepted" and rec_l_tag.claims_retired == 1
    assert routes_s_tag == [("POST", f"/api/v1/{id_small}/write")]
    assert routes_l_tag == [("POST", f"/api/v1/{id_large}/write")]

    # Every unrelated tag Claim keeps its exact Claim ID and revision (zero rewrites!).
    small_after = {
        c.value: (c.claim_id, c.revision) for c in cx_small.get(PolicyItem, "item-1").claims("tags")
    }
    large_after = {
        c.value: (c.claim_id, c.revision) for c in cx_large.get(PolicyItem, "item-1").claims("tags")
    }
    assert small_after == small_before
    assert large_after == large_before
    _assert_bounded_o1("remove_member(tags)", m_small_tag, m_large_tag)

    # 2. Subject-Ref member removal: 5 vs 100 members
    def _remove_small_ref() -> Any:
        with cx_small.tx(because="Remove one reviewer on small collection") as tx:
            tx.remove_member(
                Ref(PolicyItem, "item-1"),
                "reviewers",
                Ref(Reviewer, "rev-0002"),
                reason="superseded",
            )
        return tx.receipt

    def _remove_large_ref() -> Any:
        with cx_large.tx(because="Remove one reviewer on large collection") as tx:
            tx.remove_member(
                Ref(PolicyItem, "item-1"),
                "reviewers",
                Ref(Reviewer, "rev-0050"),
                reason="superseded",
            )
        return tx.receipt

    m_small_ref, routes_s_ref, rec_s_ref = _measure_tx(
        c_small, cx_small, root_small, _remove_small_ref
    )
    m_large_ref, routes_l_ref, rec_l_ref = _measure_tx(
        c_large, cx_large, root_large, _remove_large_ref
    )
    assert rec_s_ref.status == "accepted" and rec_s_ref.claims_retired == 1
    assert rec_l_ref.status == "accepted" and rec_l_ref.claims_retired == 1
    assert routes_s_ref == [("POST", f"/api/v1/{id_small}/write")]
    assert routes_l_ref == [("POST", f"/api/v1/{id_large}/write")]
    _assert_bounded_o1("remove_member(reviewers)", m_small_ref, m_large_ref)


def test_add_member_bounded_o1_work_on_small_vs_large_collections(
    scale_worlds: dict[str, tuple[TestClient, Cruxible, Path, str]],
) -> None:
    """Targeted add_member does bounded O(1) SDK and daemon work across ALL counters."""
    c_small, cx_small, root_small, id_small = scale_worlds["small"]
    c_large, cx_large, root_large, id_large = scale_worlds["large"]

    small_before = {
        c.value: (c.claim_id, c.revision) for c in cx_small.get(PolicyItem, "item-1").claims("tags")
    }
    large_before = {
        c.value: (c.claim_id, c.revision) for c in cx_large.get(PolicyItem, "item-1").claims("tags")
    }

    # 1. Literal string member addition: 5 vs 100 members
    def _add_small_tag() -> Any:
        with cx_small.tx(because="Add one tag on small collection") as tx:
            tx.add_member(Ref(PolicyItem, "item-1"), "tags", "tag-new", expect_absent=True)
        return tx.receipt

    def _add_large_tag() -> Any:
        with cx_large.tx(because="Add one tag on large collection") as tx:
            tx.add_member(Ref(PolicyItem, "item-1"), "tags", "tag-new", expect_absent=True)
        return tx.receipt

    m_small_tag, routes_s_tag, rec_s_tag = _measure_tx(
        c_small, cx_small, root_small, _add_small_tag
    )
    m_large_tag, routes_l_tag, rec_l_tag = _measure_tx(
        c_large, cx_large, root_large, _add_large_tag
    )
    assert rec_s_tag.status == "accepted" and rec_s_tag.claims_written == 1
    assert rec_l_tag.status == "accepted" and rec_l_tag.claims_written == 1
    assert routes_s_tag == [("POST", f"/api/v1/{id_small}/write")]
    assert routes_l_tag == [("POST", f"/api/v1/{id_large}/write")]

    # Zero unrelated members rewritten!
    small_after = {
        c.value: (c.claim_id, c.revision) for c in cx_small.get(PolicyItem, "item-1").claims("tags")
    }
    large_after = {
        c.value: (c.claim_id, c.revision) for c in cx_large.get(PolicyItem, "item-1").claims("tags")
    }
    for k, v in small_before.items():
        assert small_after[k] == v
    for k, v in large_before.items():
        assert large_after[k] == v
    assert "tag-new" in small_after and "tag-new" in large_after
    _assert_bounded_o1("add_member(tags)", m_small_tag, m_large_tag)

    # 2. Subject-Ref member addition: 5 vs 100 members
    small_new_rev = f"rev-{SMALL:04d}"
    large_new_rev = f"rev-{LARGE:04d}"

    def _add_small_ref() -> Any:
        with cx_small.tx(because="Add one reviewer on small collection") as tx:
            tx.add_member(
                Ref(PolicyItem, "item-1"),
                "reviewers",
                Ref(Reviewer, small_new_rev),
                expect_absent=True,
            )
        return tx.receipt

    def _add_large_ref() -> Any:
        with cx_large.tx(because="Add one reviewer on large collection") as tx:
            tx.add_member(
                Ref(PolicyItem, "item-1"),
                "reviewers",
                Ref(Reviewer, large_new_rev),
                expect_absent=True,
            )
        return tx.receipt

    m_small_ref, routes_s_ref, rec_s_ref = _measure_tx(
        c_small, cx_small, root_small, _add_small_ref
    )
    m_large_ref, routes_l_ref, rec_l_ref = _measure_tx(
        c_large, cx_large, root_large, _add_large_ref
    )
    assert rec_s_ref.status == "accepted" and rec_s_ref.claims_written == 1
    assert rec_l_ref.status == "accepted" and rec_l_ref.claims_written == 1
    assert routes_s_ref == [("POST", f"/api/v1/{id_small}/write")]
    assert routes_l_ref == [("POST", f"/api/v1/{id_large}/write")]
    _assert_bounded_o1("add_member(reviewers)", m_small_ref, m_large_ref)


def test_absent_member_refusal_sampling_and_noncanonical_ref_bounded_o1(
    scale_worlds: dict[str, tuple[TestClient, Cruxible, Path, str]],
) -> None:
    """Absent-member refusal sampling stays O(1); noncanonical Ref refuses cleanly."""
    from cruxible_client.contracts.errors import WriteRefusalError
    from cruxible_client.contracts.write import RetireChange, SlotRef, WriteRequest

    c_small, cx_small, root_small, id_small = scale_worlds["small"]
    c_large, cx_large, root_large, id_large = scale_worlds["large"]

    def _absent_small() -> Any:
        with pytest.raises(WriteRefusalError) as exc:
            with cx_small.tx(because="Remove absent tag on small collection") as tx:
                tx.remove_member(Ref(PolicyItem, "item-1"), "tags", "tag-does-not-exist")
        assert exc.value.code == "cruxible.write.value_not_present"
        return exc.value

    def _absent_large() -> Any:
        with pytest.raises(WriteRefusalError) as exc:
            with cx_large.tx(because="Remove absent tag on large collection") as tx:
                tx.remove_member(Ref(PolicyItem, "item-1"), "tags", "tag-does-not-exist")
        assert exc.value.code == "cruxible.write.value_not_present"
        return exc.value

    m_small, _, _ = _measure_tx(c_small, cx_small, root_small, _absent_small)
    m_large, _, _ = _measure_tx(c_large, cx_large, root_large, _absent_large)
    _assert_bounded_o1("remove_member(absent tags)", m_small, m_large)

    # Noncanonical Ref string on targeted retire returns typed value_not_present, never ValueError.
    outcome = playbill_api.playbill_write(
        id_large,
        request=WriteRequest(
            because="Retire noncanonical reviewer ref",
            changes=(
                RetireChange(
                    target=SlotRef(
                        subject="scale_cm.item/item-1",
                        field="reviewers",
                        value="scale_cm.reviewer/bad id with spaces!",
                    ),
                ),
            ),
            surface="sdk",
        ),
    )
    assert outcome.status == "refused"
    assert outcome.refusal is not None
    assert outcome.refusal.code == "cruxible.write.value_not_present"


def test_high_object_fan_in_retired_heavy_and_literal_digest_sql_probes_stay_o1() -> None:
    """SQLite VM-step probes for fan-in (5 vs 1,000), retired-heavy sampling, and literal_digest."""
    import sqlite3

    from cruxible_core.indexes.claim_units import literal_value_digest
    from cruxible_core.indexes.mvcc import (
        _SYNTHETIC_STAT1,
        mvcc_complete_schema_sql,
        mvcc_schema_specs,
        rewrite_mvcc_read_sql,
    )

    def _probe_db(fan_in: int, retired_count: int) -> dict[str, int]:
        conn = sqlite3.connect(":memory:")
        conn.executescript(mvcc_complete_schema_sql())
        conn.execute("ANALYZE")
        conn.execute("DELETE FROM sqlite_stat1")
        for tbl, idx, stat in _SYNTHETIC_STAT1:
            conn.execute(
                "INSERT INTO sqlite_stat1(tbl, idx, stat) VALUES (?,?,?)", (tbl, idx, stat)
            )
        conn.execute("ANALYZE sqlite_master")
        specs, _by_name, _lookup, _ = mvcc_schema_specs()
        for spec in specs:
            conn.execute(spec._view_sql(spec.name, "until_gen IS NULL"))
            conn.execute(spec._scalar_view_sql(f"_lj_{spec.name}", "until_gen IS NULL"))

        dict_ids: dict[str, int] = {}

        def _intern(val: str) -> int:
            existing = dict_ids.get(val)
            if existing is not None:
                return existing
            cur = conn.execute("INSERT INTO _str_dict(val, refs) VALUES (?, 1)", (val,))
            assert cur.lastrowid is not None
            dict_ids[val] = int(cur.lastrowid)
            return dict_ids[val]

        # Seed shared target subject + fan_in claims pointing to the SAME object_path.
        target_path = "subjects/scale_cm.reviewer/rev-shared.json"
        conn.execute(
            "INSERT INTO _mvcc_subjects(since_gen,until_gen,identity,path,format_tag,"
            "artifact_digest,predecessor_digest,revision,lifecycle,subject_kind,subject_id) "
            "VALUES (1,NULL,?,?,?,?,NULL,1,'live',?,?)",
            (
                "Subject:scale_cm.reviewer/rev-shared",
                target_path,
                _intern("playbill-subject-v1"),
                "sha256:" + "a" * 64,
                _intern("scale_cm.reviewer"),
                "rev-shared",
            ),
        )
        fmt_id = _intern("playbill-claim-v1")
        ct_ref_id = _intern("ClaimType:scale_cm.item.reviewers")
        ct_dig_id = _intern("sha256:" + "b" * 64)
        pred_ref_id = _intern("scale_cm.item.reviewers")
        pred_arr_id = _intern("scale_cm.item.pairs")
        role_id = _intern("normative")
        scheme_id = _intern("whole-artifact")
        blob_stmt = b"\x11" * 32

        rows_to_insert: list[tuple[Any, ...]] = []
        for i in range(fan_in):
            subj_p = _intern(f"subjects/scale_cm.item/item-{i:04d}.json")
            rows_to_insert.append(
                (
                    1,
                    None,
                    f"Claim:CLM-{i:032d}",
                    f"claims/CLM-{i:032d}.json",
                    fmt_id,
                    f"sha256:{i:064x}",
                    None,
                    1,
                    "live",
                    blob_stmt,
                    ct_ref_id,
                    ct_dig_id,
                    subj_p,
                    scheme_id,
                    "",
                    pred_ref_id,
                    None,
                    role_id,
                    "subject",
                    target_path,
                    scheme_id,
                    "",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                )
            )
        # Seed retired-heavy + live claims on item-0000 for sampling + literal_digest probes.
        item0 = _intern("subjects/scale_cm.item/item-0000.json")
        for j in range(retired_count):
            cid_num = 100_000 + j
            rows_to_insert.append(
                (
                    1,
                    None,
                    f"Claim:CLM-{cid_num:032d}",
                    f"claims/CLM-{cid_num:032d}.json",
                    fmt_id,
                    f"sha256:{cid_num:064x}",
                    None,
                    1,
                    "retired",
                    blob_stmt,
                    ct_ref_id,
                    ct_dig_id,
                    item0,
                    scheme_id,
                    "",
                    pred_ref_id,
                    None,
                    role_id,
                    "subject",
                    f"subjects/scale_cm.reviewer/ret-{j:04d}.json",
                    scheme_id,
                    "",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                )
            )
        # Seed fan_in array literals on item-0000 to probe literal_digest seek.
        target_digest = literal_value_digest(["k", "target"])
        for j in range(fan_in):
            cid_num = 200_000 + j
            dig = target_digest if j == fan_in // 2 else literal_value_digest(["k", f"v-{j}"])
            rows_to_insert.append(
                (
                    1,
                    None,
                    f"Claim:CLM-{cid_num:032d}",
                    f"claims/CLM-{cid_num:032d}.json",
                    fmt_id,
                    f"sha256:{cid_num:064x}",
                    None,
                    1,
                    "live",
                    blob_stmt,
                    ct_ref_id,
                    ct_dig_id,
                    item0,
                    scheme_id,
                    "",
                    pred_arr_id,
                    None,
                    role_id,
                    "literal",
                    None,
                    None,
                    None,
                    "array",
                    None,
                    None,
                    None,
                    dig,
                    None,
                    None,
                    None,
                    None,
                )
            )
        conn.executemany(
            "INSERT INTO _mvcc_claims VALUES (" + ",".join("?" * 31) + ")",
            rows_to_insert,
        )

        def _measure_sql(sql: str, params: tuple[Any, ...], expected_idx: str) -> int:
            rewritten = rewrite_mvcc_read_sql(sql, rewrite_left_join=True)
            plan = "\n".join(
                str(r[3]) for r in conn.execute("EXPLAIN QUERY PLAN " + rewritten, params)
            )
            assert expected_idx in plan, f"expected {expected_idx} in plan:\n{plan}"
            assert "TEMP B-TREE" not in plan, f"unexpected TEMP B-TREE in plan:\n{plan}"
            steps = [0]

            def _tick() -> int:
                steps[0] += 1
                return 0

            conn.set_progress_handler(_tick, 1)
            rows = conn.execute(rewritten, params).fetchall()
            conn.set_progress_handler(None, 0)
            assert rows, f"expected rows for {expected_idx}"
            return steps[0]

        try:
            return {
                "object_fan_in_steps": _measure_sql(
                    "SELECT c.identity, c.artifact_digest, c.role, c.object_kind, "
                    "s.subject_kind, s.subject_id, c.literal_type, c.literal_text, "
                    "c.literal_boolean, c.literal_integer_text, c.none_of "
                    "FROM claims c LEFT JOIN subjects s ON s.path = c.object_path "
                    "WHERE c.subject_path=? AND c.predicate=? AND c.object_kind='subject' "
                    "AND c.object_path=? AND c.qualifier IS NULL AND c.lifecycle='live' "
                    "ORDER BY c.identity",
                    (
                        "subjects/scale_cm.item/item-0000.json",
                        "scale_cm.item.reviewers",
                        target_path,
                    ),
                    "_mvcc_claims_by_live_slot_object",
                ),
                "refusal_sample_steps": _measure_sql(
                    "SELECT c.identity, c.artifact_digest, c.role, c.object_kind, "
                    "s.subject_kind, s.subject_id, c.literal_type, c.literal_text, "
                    "c.literal_boolean, c.literal_integer_text, c.none_of "
                    "FROM claims c LEFT JOIN subjects s ON s.path = c.object_path "
                    "WHERE c.subject_path=? AND c.predicate=? AND c.qualifier IS NULL "
                    "AND c.lifecycle='live' ORDER BY c.identity LIMIT ?",
                    ("subjects/scale_cm.item/item-0000.json", "scale_cm.item.reviewers", 8),
                    "_mvcc_claims_by_live_slot_identity",
                ),
                "literal_digest_steps": _measure_sql(
                    "SELECT c.identity FROM claims c "
                    "WHERE c.subject_path=? AND c.predicate=? AND c.object_kind='literal' "
                    "AND c.literal_type='array' AND c.literal_digest=? "
                    "AND c.qualifier IS NULL AND c.lifecycle='live' ORDER BY c.identity",
                    ("subjects/scale_cm.item/item-0000.json", "scale_cm.item.pairs", target_digest),
                    "_mvcc_claims_by_live_slot_literal_digest",
                ),
            }
        finally:
            conn.close()

    small_probe = _probe_db(fan_in=5, retired_count=5)
    large_probe = _probe_db(fan_in=1000, retired_count=1000)
    for key in ("object_fan_in_steps", "refusal_sample_steps", "literal_digest_steps"):
        assert large_probe[key] <= small_probe[key] * RATIO + 64, (
            f"{key} grew across 5 -> 1,000 rows: small={small_probe[key]}, large={large_probe[key]}"
        )


def test_unindexed_value_type_falls_back_cleanly(
    scale_worlds: dict[str, tuple[TestClient, Cruxible, Path, str]],
) -> None:
    """An unindexed value shape (None literal) returns None from slot_claims_for_value."""
    from cruxible_core.service.authoring.write_verbs import _slot_claims_for_value_at
    from cruxible_core.service.discovery.query_vocabulary import load_query_vocabulary

    _c, _cx, _root, id_small = scale_worlds["small"]
    instance = get_playbill_manager().get(id_small)
    head = instance.accepted_coordinate()
    vocab = load_query_vocabulary(instance, head)
    info = vocab.predicates["scale_cm.item.tags"]
    assert (
        _slot_claims_for_value_at(
            instance, head, "subjects/scale_cm.item/item-1.json", info.predicate, info, None
        )
        is None
    )


def test_historical_lookup_and_whole_slot_fallback_vm_steps_and_query_plans() -> None:
    """Historical MVCC lookups & whole-slot fallback stay O(1) with zero TEMP B-TREE."""
    import sqlite3

    from cruxible_core.indexes.mvcc import (
        _seed_stat1,
        mvcc_complete_schema_sql,
        mvcc_schema_specs,
        rewrite_mvcc_read_sql,
    )
    from cruxible_core.indexes.typed_state import literal_value_digest

    def _probe(n: int, *, mode: str) -> dict[str, int]:
        conn = sqlite3.connect(":memory:")
        conn.executescript(mvcc_complete_schema_sql())
        _specs, by_name, _lookup, _names = mvcc_schema_specs()
        for table in ("claims", "subjects", "claim_units", "claim_evidence"):
            spec = by_name[table]
            if mode == "historical":
                conn.execute(spec.temporal_view_sql(1))
                conn.execute(spec.scalar_temporal_view_sql(1, f"_lj_{table}"))
            else:
                conn.execute(spec.head_view_sql())
                conn.execute(spec.scalar_head_view_sql(f"_lj_{table}"))
        _seed_stat1(conn)
        conn.execute("ANALYZE sqlite_master")

        def _intern(val: str) -> int:
            row = conn.execute("SELECT id FROM _str_dict WHERE val=?", (val,)).fetchone()
            if row is not None:
                return int(row[0])
            cur = conn.execute("INSERT INTO _str_dict(val, refs) VALUES (?, 1)", (val,))
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

        fmt_id = _intern("cruxible-claim-v6")
        ct_id = _intern("ClaimType:scale_cm.item.reviewers")
        ct_dig = _intern("sha256:" + "a" * 64)
        scheme_id = _intern("whole")
        pred_rev = _intern("scale_cm.item.reviewers")
        pred_tags = _intern("scale_cm.item.tags")
        pred_arr = _intern("scale_cm.item.pairs")
        role_id = _intern("normative")
        s0 = _intern("subjects/scale_cm.item/item-0000.json")
        subj_fmt = _intern("cruxible-subject-v2")
        subj_kind = _intern("scale_cm.reviewer")
        dig0 = literal_value_digest(["k", "v-0"])

        # Seed retired + live Subjects to verify LEFT JOIN uses _mvcc_subjects_uniq_0_retired.
        subj_rows = []
        for i in range(n):
            until = 2 if i % 2 == 0 else None
            subj_rows.append(
                (
                    1,
                    until,
                    f"Subject:scale_cm.reviewer/r-{i:04d}",
                    f"subjects/scale_cm.reviewer/r-{i:04d}.json",
                    subj_fmt,
                    f"sha256:{i:064x}",
                    None,
                    1,
                    "live",
                    subj_kind,
                    f"r-{i:04d}",
                )
            )
        conn.executemany(
            "INSERT INTO _mvcc_subjects VALUES (" + ",".join("?" * 11) + ")", subj_rows
        )

        claim_rows = []
        target_obj_path = "subjects/scale_cm.reviewer/r-0000.json"
        for i in range(n):
            until = 2 if i % 2 == 0 else None
            si = _intern(f"subjects/scale_cm.item/item-{i:04d}.json")
            # High object fan-in across n subjects pointing to r-0000
            claim_rows.append(
                (
                    1,
                    until,
                    f"Claim:CLM-{i:032d}",
                    f"claims/CLM-{i:032d}.json",
                    fmt_id,
                    f"sha256:{i:064x}",
                    None,
                    1,
                    "live",
                    b"\x11" * 32,
                    ct_id,
                    ct_dig,
                    si,
                    scheme_id,
                    "",
                    pred_rev,
                    None,
                    role_id,
                    "subject",
                    target_obj_path,
                    scheme_id,
                    "",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                )
            )
            # n string tags on item-0000
            claim_rows.append(
                (
                    1,
                    until,
                    f"Claim:CLM-{100_000 + i:032d}",
                    f"claims/CLM-{100_000 + i:032d}.json",
                    fmt_id,
                    f"sha256:{100_000 + i:064x}",
                    None,
                    1,
                    "live",
                    b"\x22" * 32,
                    ct_id,
                    ct_dig,
                    s0,
                    scheme_id,
                    "",
                    pred_tags,
                    None,
                    role_id,
                    "literal",
                    None,
                    None,
                    None,
                    "string",
                    f"t-{i:04d}",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                )
            )
            # n retired Claims on item-0000/reviewers (retired-heavy whole-slot fallback)
            claim_rows.append(
                (
                    1,
                    None,
                    f"Claim:CLM-{200_000 + i:032d}",
                    f"claims/CLM-{200_000 + i:032d}.json",
                    fmt_id,
                    f"sha256:{200_000 + i:064x}",
                    None,
                    1,
                    "retired",
                    b"\x33" * 32,
                    ct_id,
                    ct_dig,
                    s0,
                    scheme_id,
                    "",
                    pred_rev,
                    None,
                    role_id,
                    "subject",
                    f"subjects/scale_cm.reviewer/r-{i:04d}.json",
                    scheme_id,
                    "",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                )
            )
            # n array literals on item-0000
            dig = dig0 if i == 0 else literal_value_digest(["k", f"v-{i}"])
            claim_rows.append(
                (
                    1,
                    until,
                    f"Claim:CLM-{300_000 + i:032d}",
                    f"claims/CLM-{300_000 + i:032d}.json",
                    fmt_id,
                    f"sha256:{300_000 + i:064x}",
                    None,
                    1,
                    "live",
                    b"\x44" * 32,
                    ct_id,
                    ct_dig,
                    s0,
                    scheme_id,
                    "",
                    pred_arr,
                    None,
                    role_id,
                    "literal",
                    None,
                    None,
                    None,
                    "array",
                    None,
                    None,
                    None,
                    dig,
                    None,
                    None,
                    None,
                    None,
                )
            )
        conn.executemany("INSERT INTO _mvcc_claims VALUES (" + ",".join("?" * 31) + ")", claim_rows)

        def _measure(
            sql: str,
            params: tuple[Any, ...],
            expected_indexes: tuple[str, ...],
            *,
            expect_nonempty: bool = True,
        ) -> int:
            rewritten = rewrite_mvcc_read_sql(sql, rewrite_left_join=True)
            plan_lines = [
                str(r[3]) for r in conn.execute("EXPLAIN QUERY PLAN " + rewritten, params)
            ]
            joined = "\n".join(plan_lines)
            for idx_name in expected_indexes:
                assert idx_name in joined, f"expected {idx_name} in {mode} plan:\n{joined}"
            assert "TEMP B-TREE" not in joined, f"unexpected TEMP B-TREE in {mode} plan:\n{joined}"
            assert "_mvcc_claims_retired" not in joined, (
                f"unexpected _mvcc_claims_retired scan in {mode} plan:\n{joined}"
            )
            assert "_mvcc_subjects_retired" not in joined, (
                f"unexpected _mvcc_subjects_retired scan in {mode} plan:\n{joined}"
            )
            assert not any(line.startswith("SCAN ") for line in plan_lines), (
                f"unexpected full table scan in {mode} plan:\n{joined}"
            )
            steps = [0]

            def _tick() -> int:
                steps[0] += 1
                return 0

            conn.set_progress_handler(_tick, 1)
            rows = conn.execute(rewritten, params).fetchall()
            conn.set_progress_handler(None, 0)
            if expect_nonempty:
                assert rows, f"expected rows for {expected_indexes} in {mode}"
            return steps[0]

        try:
            if mode == "historical":
                return {
                    "hist_object_lookup": _measure(
                        "SELECT c.identity, s.subject_kind, s.subject_id "
                        "FROM claims c LEFT JOIN subjects s ON s.path = c.object_path "
                        "WHERE c.subject_path=? AND c.predicate=? AND c.object_kind='subject' "
                        "AND c.object_path=? AND c.qualifier IS NULL AND c.lifecycle='live'",
                        (
                            "subjects/scale_cm.item/item-0000.json",
                            "scale_cm.item.reviewers",
                            target_obj_path,
                        ),
                        (
                            "_mvcc_claims_by_live_slot_object",
                            "_mvcc_claims_by_live_slot_object_retired",
                            "_mvcc_subjects_uniq_0_retired",
                        ),
                    ),
                    "hist_text_lookup": _measure(
                        "SELECT c.identity FROM claims c "
                        "WHERE c.predicate=? AND c.literal_type='string' AND c.literal_text=? "
                        "AND c.lifecycle='live' AND c.subject_path=? "
                        "AND c.object_kind='literal' AND c.qualifier IS NULL",
                        (
                            "scale_cm.item.tags",
                            "t-0000",
                            "subjects/scale_cm.item/item-0000.json",
                        ),
                        ("_mvcc_claims_by_literal_text", "_mvcc_claims_by_literal_text_retired"),
                    ),
                    "hist_literal_digest_lookup": _measure(
                        "SELECT c.identity FROM claims c "
                        "WHERE c.subject_path=? AND c.predicate=? AND c.object_kind='literal' "
                        "AND c.literal_type='array' AND c.literal_digest=? "
                        "AND c.qualifier IS NULL AND c.lifecycle='live'",
                        (
                            "subjects/scale_cm.item/item-0000.json",
                            "scale_cm.item.pairs",
                            dig0,
                        ),
                        (
                            "_mvcc_claims_by_live_slot_literal_digest",
                            "_mvcc_claims_by_live_slot_literal_digest_retired",
                        ),
                    ),
                    "hist_unordered_sample": _measure(
                        "SELECT c.identity FROM claims c "
                        "WHERE c.subject_path=? AND c.predicate=? AND c.qualifier IS NULL "
                        "AND c.lifecycle='live' LIMIT ?",
                        (
                            "subjects/scale_cm.item/item-0000.json",
                            "scale_cm.item.tags",
                            8,
                        ),
                        (
                            "_mvcc_claims_by_live_slot_identity",
                            "_mvcc_claims_by_live_slot_identity_retired",
                        ),
                    ),
                    "hist_whole_slot_fallback": _measure(
                        "SELECT c.identity, c.artifact_digest, c.role, c.object_kind, "
                        "s.subject_kind, s.subject_id "
                        "FROM claims c LEFT JOIN subjects s ON s.path = c.object_path "
                        "WHERE c.subject_path=? AND c.predicate=? AND c.qualifier IS NULL "
                        "AND c.lifecycle='live'",
                        (
                            "subjects/scale_cm.item/item-0000.json",
                            "scale_cm.item.reviewers",
                        ),
                        (
                            "_mvcc_claims_by_live_slot_identity",
                            "_mvcc_claims_by_live_slot_identity_retired",
                        ),
                    ),
                }
            # Head mode: whole-slot fallback (`slot_claims` + `slot_pin`) on retired-heavy slot
            return {
                "head_whole_slot_fallback": _measure(
                    "SELECT c.identity, c.artifact_digest, c.role, c.object_kind, "
                    "s.subject_kind, s.subject_id, c.literal_type, c.literal_text, "
                    "c.literal_boolean, c.literal_integer_text, c.none_of "
                    "FROM claims c LEFT JOIN subjects s ON s.path = c.object_path "
                    "WHERE c.subject_path=? AND c.predicate=? AND c.qualifier IS NULL "
                    "AND c.lifecycle='live'",
                    (
                        "subjects/scale_cm.item/item-0001.json",
                        "scale_cm.item.reviewers",
                    ),
                    ("_mvcc_claims_by_live_slot_identity",),
                ),
                "head_whole_slot_retired_heavy": _measure(
                    "SELECT c.identity, c.artifact_digest, c.role, c.object_kind, "
                    "s.subject_kind, s.subject_id, c.literal_type, c.literal_text, "
                    "c.literal_boolean, c.literal_integer_text, c.none_of "
                    "FROM claims c LEFT JOIN subjects s ON s.path = c.object_path "
                    "WHERE c.subject_path=? AND c.predicate=? AND c.qualifier IS NULL "
                    "AND c.lifecycle='live'",
                    (
                        "subjects/scale_cm.item/item-0000.json",
                        "scale_cm.item.reviewers",
                    ),
                    ("_mvcc_claims_by_live_slot_identity",),
                    expect_nonempty=False,
                ),
                "head_slot_pin": _measure(
                    "SELECT identity FROM claims "
                    "WHERE subject_path=? AND predicate=? AND qualifier IS NULL "
                    "AND lifecycle='live'",
                    (
                        "subjects/scale_cm.item/item-0000.json",
                        "scale_cm.item.reviewers",
                    ),
                    ("_mvcc_claims_by_live_slot_identity",),
                    expect_nonempty=False,
                ),
            }
        finally:
            conn.close()

    for mode in ("historical", "head"):
        small = _probe(5, mode=mode)
        large = _probe(1000, mode=mode)
        for key in small:
            assert large[key] <= small[key] * RATIO + 64, (
                f"{mode}.{key} grew across 5 -> 1,000 rows: small={small[key]}, large={large[key]}"
            )
