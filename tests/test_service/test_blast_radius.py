"""Unit tests for the O(min(affected, budget)) SQLite blast-radius engine."""

from __future__ import annotations

import sqlite3
from typing import Literal

from cruxible_client.contracts.claims import BASED_ON_CLAIM_PIN_ROLE
from cruxible_core.indexes.typed_state import schema_sql
from cruxible_core.service.discovery.blast_radius import (
    BlastRadiusSeed,
    compute_blast_radius,
    compute_subject_blast_radius,
    has_live_dependents,
    live_slot_incumbents,
)


def _make_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(schema_sql())
    return conn


def _add_claim(
    conn: sqlite3.Connection,
    claim_id: str,
    *,
    subject_kind: str = "decision",
    subject_id: str = "db",
    predicate: str | None = None,
    qualifier: str | None = None,
    role: str = "assert",
    lifecycle: Literal["live", "retired"] = "live",
    revision: int = 1,
    digest: str | None = None,
) -> tuple[str, str]:
    identity = f"Claim:{claim_id}"
    path = f"claims/{claim_id}.json"
    subject_path = f"subjects/{subject_kind}/{subject_id}.json"
    pred = predicate or f"{subject_kind}.choice"
    dig = digest or f"sha256:{claim_id.lower().replace('-', ''):0<64}"[:71]
    conn.execute(
        "INSERT INTO members(path, git_blob_oid, file_digest, byte_length) VALUES (?,?,?,?)",
        (path, "a" * 40, dig, 100),
    )
    conn.execute(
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
            ?, ?, 'playbill-claim-v1', ?, NULL, ?, ?,
            ?, 'ClaimType:test', ?,
            ?, 'exact', ?,
            ?, ?, ?,
            'literal', NULL, NULL, NULL,
            'string', 'val', NULL, NULL, NULL,
            NULL, NULL, NULL, NULL
        )
        """,
        (
            identity,
            path,
            dig,
            revision,
            lifecycle,
            dig,
            dig,
            subject_path,
            subject_path,
            pred,
            qualifier,
            role,
        ),
    )
    return identity, dig


def _add_based_on(
    conn: sqlite3.Connection,
    dependent_id: str,
    upstream_id: str,
    *,
    pinned_digest: str,
    ordinal: int = 0,
) -> None:
    conn.execute(
        """
        INSERT INTO pins(
            source_identity, edge_kind, ordinal, target_identity, target_digest,
            resolution_status, pin_role
        ) VALUES (?, 'required_pin', ?, ?, ?, 'resolved', ?)
        """,
        (
            f"Claim:{dependent_id}",
            ordinal,
            f"Claim:{upstream_id}",
            pinned_digest,
            BASED_ON_CLAIM_PIN_ROLE,
        ),
    )


def _add_consumed_input(
    conn: sqlite3.Connection,
    dependent_id: str,
    upstream_id: str | None,
    *,
    pinned_digest: str,
    ordinal: int = 0,
) -> None:
    status = "resolved" if upstream_id is not None else "unresolved"
    target = None if upstream_id is None else f"Claim:{upstream_id}"
    conn.execute(
        """
        INSERT INTO pins(
            source_identity, edge_kind, ordinal, target_identity, target_digest,
            resolution_status, pin_role
        ) VALUES (?, 'consumed_claim_input', ?, ?, ?, ?, NULL)
        """,
        (f"Claim:{dependent_id}", ordinal, target, pinned_digest, status),
    )


def test_zero_dependents_returns_none_by_default_and_empty_when_requested() -> None:
    conn = _make_db()
    _add_claim(conn, "CLM-A", subject_kind="decision", subject_id="db", predicate="decision.engine")

    assert compute_blast_radius(conn, [BlastRadiusSeed("CLM-A", "revised")]) is None
    assert not has_live_dependents(conn, "CLM-A")

    empty = compute_blast_radius(conn, [BlastRadiusSeed("CLM-A", "inspected")], include_empty=True)
    assert empty is not None
    assert len(empty.roots) == 1
    assert empty.roots[0].claim == "CLM-A"
    assert empty.roots[0].subject == "decision/db"
    assert empty.roots[0].field == "engine"
    assert empty.dependents == ()
    assert empty.direct_count == 0
    assert empty.transitive_count == 0
    assert empty.affected_subject_count == 0
    assert not empty.truncated


def test_transitive_chain_diamond_and_stale_detection() -> None:
    conn = _make_db()
    _, dig_a = _add_claim(conn, "CLM-A", subject_kind="decision", subject_id="db", revision=2)
    _, dig_b = _add_claim(conn, "CLM-B", subject_kind="task", subject_id="schema")
    _, dig_c = _add_claim(conn, "CLM-C", subject_kind="task", subject_id="driver")
    _add_claim(conn, "CLM-D", subject_kind="task", subject_id="deploy")

    old_dig_a = "sha256:" + "1" * 64
    _add_based_on(conn, "CLM-B", "CLM-A", pinned_digest=dig_a)
    _add_based_on(conn, "CLM-C", "CLM-A", pinned_digest=old_dig_a)
    _add_based_on(conn, "CLM-D", "CLM-B", pinned_digest=dig_b, ordinal=0)
    _add_based_on(conn, "CLM-D", "CLM-C", pinned_digest=dig_c, ordinal=1)

    assert has_live_dependents(conn, "CLM-A")
    br = compute_blast_radius(conn, [BlastRadiusSeed("CLM-A", "revised")])
    assert br is not None
    assert br.direct_count == 2
    assert br.transitive_count == 1
    assert br.max_depth_reached == 2
    assert br.affected_subjects == ("task/deploy", "task/driver", "task/schema")
    assert br.affected_subject_count == 3
    assert not br.truncated

    by_id = {d.claim: d for d in br.dependents}
    assert set(by_id) == {"CLM-B", "CLM-C", "CLM-D"}
    assert by_id["CLM-B"].depth == 1
    assert by_id["CLM-B"].via == "CLM-A"
    assert not by_id["CLM-B"].already_stale
    assert by_id["CLM-C"].depth == 1
    assert by_id["CLM-C"].already_stale is True
    assert by_id["CLM-D"].depth == 2
    assert by_id["CLM-D"].via == "CLM-B"
    assert by_id["CLM-D"].root == "CLM-A"


def test_retired_dependents_excluded_and_do_not_propagate() -> None:
    conn = _make_db()
    _, dig_a = _add_claim(conn, "CLM-A")
    _, dig_b = _add_claim(conn, "CLM-B", subject_kind="task", subject_id="old", lifecycle="retired")
    _add_claim(conn, "CLM-C", subject_kind="task", subject_id="after-old", lifecycle="live")

    _add_based_on(conn, "CLM-B", "CLM-A", pinned_digest=dig_a)
    _add_based_on(conn, "CLM-C", "CLM-B", pinned_digest=dig_b)

    assert not has_live_dependents(conn, "CLM-A")
    assert compute_blast_radius(conn, [BlastRadiusSeed("CLM-A", "revised")]) is None


def test_legacy_backing_input_resolved_and_unresolved() -> None:
    conn = _make_db()
    _, dig_a = _add_claim(conn, "CLM-A")
    _add_claim(conn, "CLM-RES", subject_kind="task", subject_id="res")
    _add_claim(conn, "CLM-UNRES", subject_kind="task", subject_id="unres")

    _add_consumed_input(conn, "CLM-RES", "CLM-A", pinned_digest=dig_a)
    _add_consumed_input(conn, "CLM-UNRES", None, pinned_digest=dig_a)

    assert has_live_dependents(conn, "CLM-A")
    br = compute_blast_radius(conn, [BlastRadiusSeed("CLM-A", "retired")])
    assert br is not None
    assert {d.claim for d in br.dependents} == {"CLM-RES", "CLM-UNRES"}
    assert all(d.edge_kind == "backing_input" for d in br.dependents)


def test_cycle_terminates_and_co_revised_roots_are_not_flagged_as_dependents() -> None:
    conn = _make_db()
    _, dig_a = _add_claim(conn, "CLM-A", subject_kind="decision", subject_id="a")
    _, dig_b = _add_claim(conn, "CLM-B", subject_kind="decision", subject_id="b")
    _add_claim(conn, "CLM-C", subject_kind="task", subject_id="c")

    # Defensive cycle A <-> B plus downstream C based on B.
    _add_based_on(conn, "CLM-B", "CLM-A", pinned_digest=dig_a)
    _add_based_on(conn, "CLM-A", "CLM-B", pinned_digest=dig_b)
    _add_based_on(conn, "CLM-C", "CLM-B", pinned_digest=dig_b)

    # Single root A terminates cleanly despite cycle.
    br_single = compute_blast_radius(conn, [BlastRadiusSeed("CLM-A", "revised")])
    assert br_single is not None
    assert [d.claim for d in br_single.dependents] == ["CLM-B", "CLM-C"]

    # When both A and B are revised together, B is a root (not a forgotten dependent)
    # and C is depth 1.
    br_both = compute_blast_radius(
        conn,
        [BlastRadiusSeed("CLM-A", "revised"), BlastRadiusSeed("CLM-B", "revised")],
    )
    assert br_both is not None
    assert [r.claim for r in br_both.roots] == ["CLM-A", "CLM-B"]
    assert [d.claim for d in br_both.dependents] == ["CLM-C"]
    assert br_both.dependents[0].depth == 1
    assert br_both.dependents[0].via == "CLM-B"


def test_node_limit_and_depth_limit_truncation() -> None:
    conn = _make_db()
    _, dig_a = _add_claim(conn, "CLM-A")
    _, dig_b = _add_claim(conn, "CLM-B", subject_kind="task", subject_id="b")
    _, dig_c = _add_claim(conn, "CLM-C", subject_kind="task", subject_id="c")
    _add_claim(conn, "CLM-D", subject_kind="task", subject_id="d")
    _add_based_on(conn, "CLM-B", "CLM-A", pinned_digest=dig_a)
    _add_based_on(conn, "CLM-C", "CLM-B", pinned_digest=dig_b)
    _add_based_on(conn, "CLM-D", "CLM-C", pinned_digest=dig_c)

    depth_cut = compute_blast_radius(conn, [BlastRadiusSeed("CLM-A", "inspected")], max_depth=2)
    assert depth_cut is not None
    assert [d.claim for d in depth_cut.dependents] == ["CLM-B", "CLM-C"]
    assert depth_cut.truncated is True
    assert depth_cut.truncated_reason == "depth_limit"

    node_cut = compute_blast_radius(conn, [BlastRadiusSeed("CLM-A", "inspected")], max_nodes=1)
    assert node_cut is not None
    assert [d.claim for d in node_cut.dependents] == ["CLM-B"]
    assert node_cut.truncated is True
    assert node_cut.truncated_reason == "node_limit"


def test_subject_blast_radius_and_live_slot_incumbents() -> None:
    conn = _make_db()
    _, dig_1 = _add_claim(
        conn, "CLM-1", subject_kind="decision", subject_id="db", predicate="decision.engine"
    )
    _, dig_2 = _add_claim(
        conn, "CLM-2", subject_kind="decision", subject_id="db", predicate="decision.hosting"
    )
    _add_claim(conn, "CLM-T1", subject_kind="task", subject_id="t1")
    _add_claim(conn, "CLM-T2", subject_kind="task", subject_id="t2")
    _add_based_on(conn, "CLM-T1", "CLM-1", pinned_digest=dig_1)
    _add_based_on(conn, "CLM-T2", "CLM-2", pinned_digest=dig_2)

    br = compute_subject_blast_radius(conn, "subjects/decision/db.json")
    assert {r.claim for r in br.roots} == {"CLM-1", "CLM-2"}
    assert {d.claim for d in br.dependents} == {"CLM-T1", "CLM-T2"}
    assert br.direct_count == 2

    incumbents = live_slot_incumbents(
        conn,
        subject_path="subjects/decision/db.json",
        predicate="decision.engine",
        qualifier=None,
    )
    assert incumbents == ("CLM-1",)


def test_get_detail_dependents_claim_subject_card_hint_and_historical(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from cruxible_client.contracts.get_reads import GetClaimCard, GetRequest
    from cruxible_client.contracts.get_text import render_get
    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.discovery.get import service_playbill_get
    from cruxible_core.storage.cas import BodyAccessContext
    from tests.core_support._write_support import KIND, caller, seed_write_surface

    instance, _owner = seed_write_surface(tmp_path)
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    # Create three work items forming A <- B <- C via based_on.
    out1 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Establish premise A.",
                "changes": [
                    {"op": "create", "label": "a", "subject_kind": KIND, "key": "premise-a"},
                    {"op": "set", "subject": {"created": "a"}, "field": "status", "value": "ready"},
                ],
            }
        ),
        caller=caller(),
    )
    assert out1.status == "accepted"
    claim_a = next(c.claim for c in out1.changes if c.field == "status")
    assert claim_a is not None
    coord_before_dependents = instance.accepted_coordinate().git_oid

    # Before any dependents exist, GetClaimCard.next does not advertise dependents.
    card_before = service_playbill_get(
        instance, request=GetRequest(ref=claim_a, detail="summary", surface="cli"), access=access
    )
    assert isinstance(card_before.card, GetClaimCard)
    assert not any("--detail dependents" in hint for hint in card_before.card.next)

    out2 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Build B based on A and C based on B.",
                "changes": [
                    {"op": "create", "label": "b", "subject_kind": KIND, "key": "downstream-b"},
                    {
                        "op": "set",
                        "subject": {"created": "b"},
                        "field": "status",
                        "value": "ready",
                        "based_on": [claim_a],
                    },
                    {"op": "create", "label": "c", "subject_kind": KIND, "key": "downstream-c"},
                    {
                        "op": "set",
                        "subject": {"created": "c"},
                        "field": "status",
                        "value": "ready",
                        "based_on": ["b#status"],
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert out2.status == "accepted"
    claim_b = next(c.claim for c in out2.changes if c.subject == f"{KIND}/downstream-b" and c.claim)
    claim_c = next(c.claim for c in out2.changes if c.subject == f"{KIND}/downstream-c" and c.claim)
    assert claim_b is not None and claim_c is not None

    # Now GetClaimCard.next advertises --detail dependents.
    card_after = service_playbill_get(
        instance, request=GetRequest(ref=claim_a, detail="summary", surface="cli"), access=access
    )
    assert isinstance(card_after.card, GetClaimCard)
    assert any("--detail dependents" in hint for hint in card_after.card.next)

    # Claim-level detail="dependents" returns transitive chain B (depth 1) and C (depth 2).
    dep_claim = service_playbill_get(
        instance, request=GetRequest(ref=claim_a, detail="dependents", surface="cli"), access=access
    )
    assert dep_claim.dependents is not None
    assert dep_claim.dependents.direct_count == 1
    assert dep_claim.dependents.transitive_count == 1
    assert [(d.claim, d.depth, d.via, d.root) for d in dep_claim.dependents.dependents] == [
        (claim_b, 1, claim_a, claim_a),
        (claim_c, 2, claim_b, claim_a),
    ]
    rendered = render_get(dep_claim)
    assert rendered is not None
    assert (
        "blast radius: 2 downstream Claims across 2 Subjects (1 direct, 1 transitive, max depth 2)"
    ) in rendered
    assert claim_b in rendered and claim_c in rendered

    # Subject-level detail="dependents" aggregates live Claims on premise-a.
    dep_subject = service_playbill_get(
        instance,
        request=GetRequest(ref=f"{KIND}/premise-a", detail="dependents", surface="cli"),
        access=access,
    )
    assert dep_subject.dependents is not None
    assert {d.claim for d in dep_subject.dependents.dependents} == {claim_b, claim_c}

    # Historical --at before dependents existed returns empty BlastRadius cleanly.
    dep_hist = service_playbill_get(
        instance,
        request=GetRequest(
            ref=claim_a, detail="dependents", at=coord_before_dependents, surface="cli"
        ),
        access=access,
    )
    assert dep_hist.dependents is not None
    assert dep_hist.dependents.dependents == ()
    assert render_get(dep_hist) == "(no live Claims depend on this Claim)"
