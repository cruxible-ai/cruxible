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
