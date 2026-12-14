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

    # Bounded O(1) assertions across ALL SDK + daemon counters!
    for counter, slack in (
        ("http_calls", 0),
        ("payload_bytes", 256),
        ("sql_statements", 12),
        ("sql_vm_steps", 2048),
        ("git_blob_reads", 4),
        ("cas_body_reads", 2),
        ("claim_parses", 2),
        ("claim_parses_uncached", 2),
        ("canonical_encodes", 16),
        ("canonical_digests", 8),
    ):
        s_val = m_small_tag.get(counter, 0)
        l_val = m_large_tag.get(counter, 0)
        assert l_val <= s_val * RATIO + slack, (
            f"remove_member(tags) {counter} grew with collection size: "
            f"small({SMALL})={s_val}, large({LARGE})={l_val} "
            f"(limit={s_val * RATIO + slack})"
        )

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

    for counter, slack in (
        ("http_calls", 0),
        ("payload_bytes", 256),
        ("sql_statements", 12),
        ("sql_vm_steps", 2048),
        ("git_blob_reads", 4),
        ("cas_body_reads", 2),
        ("claim_parses", 2),
        ("claim_parses_uncached", 2),
        ("canonical_encodes", 16),
        ("canonical_digests", 8),
    ):
        s_val = m_small_ref.get(counter, 0)
        l_val = m_large_ref.get(counter, 0)
        assert l_val <= s_val * RATIO + slack, (
            f"remove_member(reviewers) {counter} grew with collection size: "
            f"small({SMALL})={s_val}, large({LARGE})={l_val} "
            f"(limit={s_val * RATIO + slack})"
        )


def test_add_member_bounded_client_and_zero_unrelated_rewrites_on_small_vs_large_collections(
    scale_worlds: dict[str, tuple[TestClient, Cruxible, Path, str]],
) -> None:
    """Targeted add_member sends O(1) SDK traffic and rewrites zero unrelated members."""
    c_small, cx_small, root_small, id_small = scale_worlds["small"]
    c_large, cx_large, root_large, id_large = scale_worlds["large"]

    small_before = {
        c.value: (c.claim_id, c.revision) for c in cx_small.get(PolicyItem, "item-1").claims("tags")
    }
    large_before = {
        c.value: (c.claim_id, c.revision) for c in cx_large.get(PolicyItem, "item-1").claims("tags")
    }

    def _add_small() -> Any:
        with cx_small.tx(because="Add one tag on small collection") as tx:
            tx.add_member(Ref(PolicyItem, "item-1"), "tags", "tag-new", expect_absent=True)
        return tx.receipt

    def _add_large() -> Any:
        with cx_large.tx(because="Add one tag on large collection") as tx:
            tx.add_member(Ref(PolicyItem, "item-1"), "tags", "tag-new", expect_absent=True)
        return tx.receipt

    m_small, routes_s, rec_s = _measure_tx(c_small, cx_small, root_small, _add_small)
    m_large, routes_l, rec_l = _measure_tx(c_large, cx_large, root_large, _add_large)
    assert rec_s.status == "accepted" and rec_s.claims_written == 1
    assert rec_l.status == "accepted" and rec_l.claims_written == 1
    assert routes_s == [("POST", f"/api/v1/{id_small}/write")]
    assert routes_l == [("POST", f"/api/v1/{id_large}/write")]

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

    # SDK work + CAS/uncached-parse/encode/digest/file-open/projection-bind work stay O(1).
    for counter, slack in (
        ("http_calls", 0),
        ("payload_bytes", 256),
        ("cas_body_reads", 2),
        ("claim_parses_uncached", 2),
        ("canonical_encodes", 32),
        ("canonical_digests", 8),
        ("file_opens", 8),
        ("projection_binds", 1),
    ):
        s_val = m_small.get(counter, 0)
        l_val = m_large.get(counter, 0)
        assert l_val <= s_val * RATIO + slack, (
            f"add_member(tags) {counter} grew with collection size: "
            f"small({SMALL})={s_val}, large({LARGE})={l_val}"
        )
