"""Blast-radius reads, dry-run writes, and proposal reviews cost the affected graph, not the world.

Two worlds differ only in unrelated Subjects/Claims (50 vs 500): both hold the same
3-hop ``based_on`` chain ``prem-a <- dep-b <- dep-c <- dep-d`` plus a pending proposal
revising ``prem-a``. Measured, each warm:

- ``get_claim_dependents``: ``get CLM-a --detail dependents``
- ``get_subject_dependents``: ``get kind/prem-a --detail dependents``
- ``write_dry_run_revise``: ``write --dry-run`` revising ``prem-a`` (populates ``blast_radius``)
- ``proposal_review_summary``: ``service_review_summary`` on the pending revision of ``prem-a``

Rule: for every route and counter ``LARGE <= SMALL * RATIO + SLACK`` (the scale guard's),
with identical blast-radius answers at both sizes.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.get_reads import GetRequest
from cruxible_client.contracts.write import WriteRequest
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.authoring.write_verbs import service_playbill_write
from cruxible_core.service.discovery.get import service_playbill_get
from cruxible_core.service.proposals.summary import service_review_summary
from cruxible_core.storage.cas import BodyAccessContext
from tests.core_support._write_support import KIND, caller, seed_write_surface
from tests.test_scale._counters import counting, trace_sqlite
from tests.test_scale.test_scale_guard import RATIO, SLACK

SIZES = (50, 500)
COUNTED = ("sql_statements", "sql_vm_steps", "claim_parses", "git_blob_reads")
_ACCESS = BodyAccessContext(principal_id="reviewer", can_read_body=True)
ROUTES = (
    "get_claim_dependents",
    "get_subject_dependents",
    "write_dry_run_revise",
    "proposal_review_summary",
)


def _world(root: Path, unrelated: int) -> tuple[PlaybillInstance, dict[str, str]]:
    root.mkdir(parents=True, exist_ok=True)
    instance, _owner = seed_write_surface(root)

    # Seed unrelated subjects and claims in one batch per 50 items to build fast.
    for start in range(0, unrelated, 50):
        changes: list[dict[str, Any]] = []
        for idx in range(start, min(start + 50, unrelated)):
            label = f"u{idx}"
            changes.append({"op": "create", "label": label, "subject_kind": KIND, "key": label})
            changes.append(
                {
                    "op": "set",
                    "subject": {"created": label},
                    "field": "status",
                    "value": "ready",
                }
            )
        out = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {"because": "Seed unrelated population.", "changes": changes}
            ),
            caller=caller(),
        )
        assert out.status == "accepted", out

    # Seed the fixed 3-hop chain A <- B <- C <- D.
    chain = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed fixed 3-hop based_on chain.",
                "changes": [
                    {"op": "create", "label": "a", "subject_kind": KIND, "key": "prem-a"},
                    {"op": "set", "subject": {"created": "a"}, "field": "status", "value": "ready"},
                    {"op": "create", "label": "b", "subject_kind": KIND, "key": "dep-b"},
                    {
                        "op": "set",
                        "subject": {"created": "b"},
                        "field": "status",
                        "value": "ready",
                        "based_on": ["a#status"],
                    },
                    {"op": "create", "label": "c", "subject_kind": KIND, "key": "dep-c"},
                    {
                        "op": "set",
                        "subject": {"created": "c"},
                        "field": "status",
                        "value": "ready",
                        "based_on": ["b#status"],
                    },
                    {"op": "create", "label": "d", "subject_kind": KIND, "key": "dep-d"},
                    {
                        "op": "set",
                        "subject": {"created": "d"},
                        "field": "status",
                        "value": "ready",
                        "based_on": ["c#status"],
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert chain.status == "accepted", chain
    claim_a = next(c.claim for c in chain.changes if c.subject == f"{KIND}/prem-a" and c.claim)
    assert claim_a is not None

    staged = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Stage revision of prem-a.",
                "accept": "never",
                "changes": [
                    {"op": "set", "subject": f"{KIND}/prem-a", "field": "status", "value": "done"}
                ],
            }
        ),
        caller=caller(),
    )
    assert staged.status == "awaiting_approval" and staged.proposal is not None
    return instance, {
        "claim_a": claim_a,
        "subject_a": f"{KIND}/prem-a",
        "proposal_id": staged.proposal.proposal_id,
    }


def _run(instance: PlaybillInstance, ids: dict[str, str], route: str) -> Any:
    if route == "get_claim_dependents":
        res = service_playbill_get(
            instance,
            request=GetRequest(ref=ids["claim_a"], detail="dependents"),
            access=_ACCESS,
        )
        assert res.dependents is not None
        return [(d.subject, d.depth) for d in res.dependents.dependents]
    if route == "get_subject_dependents":
        res = service_playbill_get(
            instance,
            request=GetRequest(ref=ids["subject_a"], detail="dependents"),
            access=_ACCESS,
        )
        assert res.dependents is not None
        return [(d.subject, d.depth) for d in res.dependents.dependents]
    if route == "write_dry_run_revise":
        out = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {
                    "because": "Preview premise change.",
                    "dry_run": True,
                    "changes": [
                        {
                            "op": "set",
                            "subject": ids["subject_a"],
                            "field": "status",
                            "value": "done",
                        }
                    ],
                }
            ),
            caller=caller(),
        )
        assert out.blast_radius is not None
        return [(d.subject, d.depth) for d in out.blast_radius.dependents]
    summary = service_review_summary(instance, proposal_id=ids["proposal_id"], access=_ACCESS)
    assert summary.blast_radius is not None
    return [(d.subject, d.depth) for d in summary.blast_radius.dependents]


@pytest.fixture(scope="module")
def measured(tmp_path_factory: pytest.TempPathFactory) -> Iterator[list[dict[str, Any]]]:
    root = tmp_path_factory.mktemp("blast-radius-cost")
    out: list[dict[str, Any]] = []
    with trace_sqlite(root):
        for size in SIZES:
            instance, ids = _world(root / f"u{size}", size)
            counts: dict[str, Any] = {}
            for route in ROUTES:
                _run(instance, ids, route)
                with counting(root) as window:
                    answer = _run(instance, ids, route)
                assert not window.unexplained, window.unexplained
                counts[route] = {
                    "answer": answer,
                    **{counter: window.counts[counter] for counter in COUNTED},
                }
            out.append(counts)
    yield out


@pytest.mark.parametrize("route", ROUTES)
def test_blast_radius_routes_are_flat_in_unrelated_population(
    measured: list[dict[str, Any]], route: str
) -> None:
    small, large = (sized[route] for sized in measured)
    assert small["answer"] == large["answer"], (small, large)
    assert small["answer"] == [(f"{KIND}/dep-b", 1), (f"{KIND}/dep-c", 2), (f"{KIND}/dep-d", 3)]
    for counter in COUNTED:
        assert large[counter] <= small[counter] * RATIO + SLACK[counter], (route, counter, measured)


# ---------------------------------------------------------------------------
# Hub fan-out (live and retired) and wide-Subject root-bound scale guard
# ---------------------------------------------------------------------------

HUB_SIZES = (70, 700)
HUB_ROUTES = (
    "live_hub_blast_radius",
    "live_hub_card_hint",
    "retired_hub_blast_radius",
    "retired_hub_card_hint",
    "non_claim_pin_hub",
    "retired_slot_incumbents",
    "wide_subject_blast_radius",
)


def _hub_db(path: Path, fanout: int) -> Any:
    import sqlite3

    from cruxible_client.contracts.claims import BASED_ON_CLAIM_PIN_ROLE
    from cruxible_core.indexes.typed_state import schema_sql

    conn = sqlite3.connect(path)
    conn.executescript(schema_sql())

    rows: list[tuple[str, str, str, str, str, str, str]] = [
        (
            "CLM-livehub",
            KIND,
            "live-hub",
            f"{KIND}.status",
            "live",
            "sha256:lh",
            "subjects/project.work_item/live-hub.json",
        ),
        (
            "CLM-rethub",
            KIND,
            "ret-hub",
            f"{KIND}.status",
            "live",
            "sha256:rh",
            "subjects/project.work_item/ret-hub.json",
        ),
        (
            "CLM-nonclaimhub",
            KIND,
            "nc-hub",
            f"{KIND}.status",
            "live",
            "sha256:nch",
            f"subjects/{KIND}/nc-hub.json",
        ),
    ]
    for i in range(fanout):
        rows.append(
            (
                f"CLM-ld-{i:05d}",
                KIND,
                f"ld-{i:05d}",
                f"{KIND}.status",
                "live",
                f"sha256:ld{i}",
                f"subjects/{KIND}/ld-{i:05d}.json",
            )
        )
        rows.append(
            (
                f"CLM-rd-{i:05d}",
                KIND,
                f"rd-{i:05d}",
                f"{KIND}.status",
                "retired",
                f"sha256:rd{i}",
                f"subjects/{KIND}/rd-{i:05d}.json",
            )
        )
        rows.append(
            (
                f"CLM-ws-{i:05d}",
                KIND,
                "wide-subj",
                f"{KIND}.field_{i:05d}",
                "live",
                f"sha256:ws{i}",
                f"subjects/{KIND}/wide-subj.json",
            )
        )
        rows.append(
            (
                f"CLM-rs-{i:05d}",
                KIND,
                "ret-slot",
                f"{KIND}.status",
                "retired",
                f"sha256:rs{i}",
                f"subjects/{KIND}/ret-slot.json",
            )
        )

    conn.executemany(
        "INSERT INTO members(path, git_blob_oid, file_digest, byte_length) VALUES (?, ?, ?, 100)",
        [(f"claims/{cid}.json", "a" * 40, dig) for cid, _, _, _, _, dig, _ in rows],
    )
    conn.executemany(
        """
        INSERT INTO claims(
            identity, path, format_tag, artifact_digest, predecessor_digest, revision, lifecycle,
            statement_digest, claim_type_identity, claim_type_digest,
            subject_path, subject_selector_scheme, subject_selector_value,
            predicate, qualifier, role,
            object_kind, object_path, object_selector_scheme, object_selector_value,
            literal_type, literal_text, literal_boolean, literal_integer_text, literal_digest,
            none_of, effective_from_us, effective_until_us, shell_context_digest
        ) VALUES (
            ?, ?, 'playbill-claim-v1', ?, NULL, 1, ?,
            ?, 'ClaimType:test', ?,
            ?, 'exact', ?,
            ?, NULL, 'assert',
            'literal', NULL, NULL, NULL,
            'string', 'val', NULL, NULL, NULL,
            NULL, NULL, NULL, NULL
        )
        """,
        [
            (
                f"Claim:{cid}",
                f"claims/{cid}.json",
                dig,
                lc,
                dig,
                dig,
                sp,
                sp,
                pred,
            )
            for cid, _, _, pred, lc, dig, sp in rows
        ],
    )
    conn.executemany(
        """
        INSERT INTO pins(
            source_identity, edge_kind, ordinal, target_identity, target_digest,
            resolution_status, pin_role
        ) VALUES (?, 'required_pin', 0, ?, ?, 'resolved', ?)
        """,
        [
            (f"Claim:CLM-ld-{i:05d}", "Claim:CLM-livehub", "sha256:lh", BASED_ON_CLAIM_PIN_ROLE)
            for i in range(fanout)
        ]
        + [
            (f"Claim:CLM-rd-{i:05d}", "Claim:CLM-rethub", "sha256:rh", BASED_ON_CLAIM_PIN_ROLE)
            for i in range(fanout)
        ]
        + [
            (
                f"Subject:{KIND}/nc-{i:05d}",
                "Claim:CLM-nonclaimhub",
                "sha256:nch",
                BASED_ON_CLAIM_PIN_ROLE,
            )
            for i in range(fanout)
        ],
    )
    conn.commit()
    return conn


def _run_hub(conn: Any, route: str) -> Any:
    from cruxible_core.service.discovery.blast_radius import (
        BlastRadiusSeed,
        compute_blast_radius,
        compute_subject_blast_radius,
        has_live_dependents,
        live_slot_incumbents_bounded,
    )

    if route == "live_hub_blast_radius":
        res = compute_blast_radius(
            conn,
            (BlastRadiusSeed(claim_id="CLM-livehub", trigger="inspected"),),
            max_nodes=5,
            include_empty=True,
        )
        assert res is not None and len(res.dependents) == 5
        assert res.truncated is True and res.truncated_reason == "node_limit"
        return [d.claim for d in res.dependents]
    if route == "live_hub_card_hint":
        found = has_live_dependents(conn, "CLM-livehub", claim_digest="sha256:lh")
        assert found is True
        return found
    if route == "retired_hub_blast_radius":
        res = compute_blast_radius(
            conn,
            (BlastRadiusSeed(claim_id="CLM-rethub", trigger="inspected"),),
            max_nodes=5,
            max_inspected=32,
            include_empty=False,
        )
        assert res is not None and res.dependents == ()
        assert res.truncated is True and res.truncated_reason == "scan_limit"
        return (len(res.dependents), res.truncated_reason)
    if route == "retired_hub_card_hint":
        found = has_live_dependents(conn, "CLM-rethub", claim_digest="sha256:rh")
        # Both sizes exceed scan_limit (64) so the conservative probe returns True.
        assert found is True
        return found
    if route == "non_claim_pin_hub":
        res = compute_blast_radius(
            conn,
            (BlastRadiusSeed(claim_id="CLM-nonclaimhub", trigger="inspected"),),
            max_nodes=5,
            max_inspected=1,
            include_empty=True,
        )
        assert res is not None and res.dependents == () and res.truncated is False
        found = has_live_dependents(conn, "CLM-nonclaimhub", claim_digest="sha256:nch")
        assert found is False
        return (len(res.dependents), found)
    if route == "retired_slot_incumbents":
        incumbents, truncated = live_slot_incumbents_bounded(
            conn,
            subject_path=f"subjects/{KIND}/ret-slot.json",
            predicate=f"{KIND}.status",
            qualifier=None,
            scan_limit=32,
        )
        assert incumbents == () and truncated is True
        return (incumbents, truncated)
    res = compute_subject_blast_radius(
        conn,
        f"subjects/{KIND}/wide-subj.json",
        max_nodes=5,
        max_roots=5,
    )
    assert res is not None and len(res.roots) == 5
    assert res.truncated is True and res.truncated_reason == "root_limit"
    return [r.claim for r in res.roots]


@pytest.fixture(scope="module")
def hub_measured(tmp_path_factory: pytest.TempPathFactory) -> Iterator[list[dict[str, Any]]]:
    root = tmp_path_factory.mktemp("blast-radius-hub-cost")
    out: list[dict[str, Any]] = []
    with trace_sqlite(root):
        for fanout in HUB_SIZES:
            conn = _hub_db(root / f"hub_{fanout}.sqlite", fanout)
            try:
                counts: dict[str, Any] = {}
                for route in HUB_ROUTES:
                    _run_hub(conn, route)
                    with counting(root) as window:
                        answer = _run_hub(conn, route)
                    assert not window.unexplained, window.unexplained
                    counts[route] = {
                        "answer": answer,
                        "sql_statements": window.counts["sql_statements"],
                        "sql_vm_steps": window.counts["sql_vm_steps"],
                    }
                out.append(counts)
            finally:
                conn.close()
    yield out


@pytest.mark.parametrize("route", HUB_ROUTES)
def test_blast_radius_is_flat_in_hub_fanout_and_wide_subject_size(
    hub_measured: list[dict[str, Any]], route: str
) -> None:
    small, large = (sized[route] for sized in hub_measured)
    assert small["answer"] == large["answer"], (small, large)
    for counter in ("sql_statements", "sql_vm_steps"):
        assert large[counter] <= small[counter] * RATIO + SLACK[counter], (
            route,
            counter,
            hub_measured,
        )
