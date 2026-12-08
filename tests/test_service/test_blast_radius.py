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
    compute_subject_field_blast_radius,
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


def test_write_dry_run_contend_retire_accept_and_live_proposal_review_blast_radius(
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    from cruxible_client.contracts.text_display import render_review_summary, render_write_outcome
    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.proposals.review import (
        render_playbill_proposal_review_pointer,
        service_review_playbill_proposal,
    )
    from cruxible_core.service.proposals.summary import service_review_summary
    from cruxible_core.storage.cas import BodyAccessContext
    from tests.core_support._write_support import KIND, caller, seed_write_surface

    instance, _owner = seed_write_surface(tmp_path)
    access = BodyAccessContext(principal_id="reviewer", can_read_body=True)

    # Seed A <- B <- C chain.
    seed = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Establish A <- B <- C dependency chain.",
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
                ],
            }
        ),
        caller=caller(),
    )
    assert seed.status == "accepted"
    assert seed.blast_radius is None
    claim_a = next(c.claim for c in seed.changes if c.subject == f"{KIND}/prem-a" and c.claim)
    claim_b = next(c.claim for c in seed.changes if c.subject == f"{KIND}/dep-b" and c.claim)
    claim_c = next(c.claim for c in seed.changes if c.subject == f"{KIND}/dep-c" and c.claim)
    assert claim_a and claim_b and claim_c

    # 1. Dry-run revision of A previews transitive blast radius (B depth 1, C depth 2).
    dry_rev = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Reconsider premise A.",
                "dry_run": True,
                "changes": [
                    {"op": "set", "subject": f"{KIND}/prem-a", "field": "status", "value": "done"}
                ],
            }
        ),
        caller=caller(),
    )
    assert dry_rev.status == "would_accept"
    assert dry_rev.blast_radius is not None
    assert dry_rev.blast_radius.roots[0].trigger == "revised"
    assert [(d.claim, d.depth, d.via) for d in dry_rev.blast_radius.dependents] == [
        (claim_b, 1, claim_a),
        (claim_c, 2, claim_b),
    ]
    assert "blast radius: 2 downstream Claims" in render_write_outcome(dry_rev)

    # 2. Same-value no-op restatement and same-value re-observation both have no blast radius.
    noop = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Establish A <- B <- C dependency chain.",
                "dry_run": True,
                "changes": [
                    {"op": "set", "subject": f"{KIND}/prem-a", "field": "status", "value": "ready"}
                ],
            }
        ),
        caller=caller(),
    )
    assert noop.status == "unchanged"
    assert noop.blast_radius is None

    reobserve = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Re-verify premise A with fresh own-words rationale.",
                "dry_run": True,
                "changes": [
                    {"op": "set", "subject": f"{KIND}/prem-a", "field": "status", "value": "ready"}
                ],
            }
        ),
        caller=caller(),
    )
    assert reobserve.status == "would_accept"
    assert reobserve.blast_radius is None

    # 3. Dry-run retire of A previews blast radius with trigger="retired".
    dry_retire = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Retire premise A.",
                "dry_run": True,
                "changes": [{"op": "retire", "target": claim_a}],
            }
        ),
        caller=caller(),
    )
    assert dry_retire.status == "would_accept"
    assert dry_retire.blast_radius is not None
    assert dry_retire.blast_radius.roots[0].trigger == "retired"
    assert [d.claim for d in dry_retire.blast_radius.dependents] == [claim_b, claim_c]

    # 4. Dry-run --contend against A previews blast radius with trigger="contended".
    dry_contend = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Challenge premise A with a contender.",
                "dry_run": True,
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/prem-a",
                        "field": "status",
                        "value": "done",
                        "contend": True,
                    }
                ],
            }
        ),
        caller=caller(),
    )
    assert dry_contend.status == "would_accept"
    assert dry_contend.blast_radius is not None
    assert dry_contend.blast_radius.roots[0].trigger == "contended"
    assert [d.claim for d in dry_contend.blast_radius.dependents] == [claim_b, claim_c]

    # 5. Proposal awaiting approval (contending with A) shows blast_radius in WriteOutcome,
    # ProposalReviewSummary, AND ProposalReview, and updates live when D lands after submission!
    staged = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Stage challenge to premise A before approval.",
                "accept": "never",
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/prem-a",
                        "field": "status",
                        "value": "done",
                        "contend": True,
                    }
                ],
            }
        ),
        caller=caller(),
    )
    assert staged.status == "awaiting_approval"
    assert staged.proposal is not None
    assert staged.blast_radius is not None
    assert [d.claim for d in staged.blast_radius.dependents] == [claim_b, claim_c]

    proposal_id = staged.proposal.proposal_id
    summary_before = service_review_summary(instance, proposal_id=proposal_id, access=access)
    assert summary_before.blast_radius is not None
    assert summary_before.blast_radius.roots[0].trigger == "contended"
    assert [d.claim for d in summary_before.blast_radius.dependents] == [claim_b, claim_c]
    assert "Blast radius: 2 downstream Claims" in render_review_summary(summary_before)

    # Land a new dependent D based_on C while the proposal awaits approval.
    add_d = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Add downstream D pinned to C.",
                "changes": [
                    {"op": "create", "label": "d", "subject_kind": KIND, "key": "dep-d"},
                    {
                        "op": "set",
                        "subject": {"created": "d"},
                        "field": "status",
                        "value": "ready",
                        "based_on": [claim_c],
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert add_d.status == "accepted"
    claim_d = next(c.claim for c in add_d.changes if c.subject == f"{KIND}/dep-d" and c.claim)
    assert claim_d is not None

    # Warm ProposalReviewSummary AND detailed ProposalReview both reflect D live!
    summary_live = service_review_summary(instance, proposal_id=proposal_id, access=access)
    assert summary_live.blast_radius is not None
    assert [d.claim for d in summary_live.blast_radius.dependents] == [claim_b, claim_c, claim_d]
    assert summary_live.blast_radius.max_depth_reached == 3

    detailed = service_review_playbill_proposal(
        instance, proposal_id=proposal_id, detail=True, access=access
    )
    assert isinstance(detailed.blast_radius, type(summary_live.blast_radius))
    assert detailed.blast_radius is not None
    assert [d.claim for d in detailed.blast_radius.dependents] == [claim_b, claim_c, claim_d]
    assert "Blast radius: 3 downstream Claims" in render_playbill_proposal_review_pointer(detailed)  # type: ignore[arg-type]

    # 6. Accepted revision of A reports blast_radius without falsely marking fresh B already_stale.
    accepted = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Overturn premise A.",
                "changes": [
                    {"op": "set", "subject": f"{KIND}/prem-a", "field": "status", "value": "done"}
                ],
            }
        ),
        caller=caller(),
    )
    assert accepted.status == "accepted"
    assert accepted.blast_radius is not None
    assert [d.claim for d in accepted.blast_radius.dependents] == [claim_b, claim_c, claim_d]
    assert accepted.blast_radius.dependents[0].already_stale is False


def test_c14_withheld_summary_keeps_structural_blast_radius_without_leaking_values(
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """Real restricted Capture with downstream dependent: summary + detailed review withhold
    proposed values and Capture text while keeping accepted structural blast_radius."""

    from cruxible_client.contracts.proposal_summary import ProposalReviewSummary
    from cruxible_client.contracts.text_display import render_review_summary
    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.proposals.review import (
        service_review_playbill_proposal,
        withhold_review_values,
    )
    from cruxible_core.service.proposals.summary import service_review_summary
    from cruxible_core.storage.cas import BodyAccessContext
    from tests.core_support._support import initialize_local
    from tests.core_support._write_support import (
        KIND,
        REPORTS,
        caller,
        report_evidence,
        seed_write_vocabulary,
    )

    instance, _owner = initialize_local(tmp_path)
    restricted_reports = REPORTS.model_copy(update={"body_access": "restricted"})
    seed_write_vocabulary(instance, capture_contracts=(restricted_reports,))
    workspace = tmp_path / "workspace"

    # Seed A (measured=10, backed by restricted repo.reports) <- B (based_on a#measured).
    seed = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Establish A <- B for real C14 withholding check.",
                "changes": [
                    {"op": "create", "label": "a", "subject_kind": KIND, "key": "c14-a"},
                    {
                        "op": "set",
                        "subject": {"created": "a"},
                        "field": "measured",
                        "value": 10,
                        "evidence": report_evidence(workspace, "Baseline count: 10"),
                    },
                    {"op": "create", "label": "b", "subject_kind": KIND, "key": "c14-b"},
                    {
                        "op": "set",
                        "subject": {"created": "b"},
                        "field": "status",
                        "value": "ready",
                        "based_on": ["a#measured"],
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert seed.status == "accepted", seed
    claim_b = next(c.claim for c in seed.changes if c.subject == f"{KIND}/c14-b" and c.claim)
    assert claim_b is not None

    # Stage a revision of c14-a#measured backed by a newly landed restricted Capture.
    secret_lexeme = "CONFIDENTIAL-ANCHOR-9e7c"
    secret_value = 987654321
    staged = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Revise c14-a from restricted report.",
                "accept": "never",
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/c14-a",
                        "field": "measured",
                        "value": secret_value,
                        "evidence": report_evidence(workspace, secret_lexeme),
                    }
                ],
            }
        ),
        caller=caller(),
    )
    assert staged.status == "awaiting_approval" and staged.proposal is not None, staged
    proposal_id = staged.proposal.proposal_id

    # Unprivileged reader (no restricted access): withheld is populated, secret value &
    # Capture text absent, proposed value withheld, yet accepted structural blast_radius names B.
    unpriv = BodyAccessContext(principal_id="unprivileged", can_read_body=True)
    summary_unpriv = service_review_summary(instance, proposal_id=proposal_id, access=unpriv)
    assert isinstance(summary_unpriv, ProposalReviewSummary)
    assert summary_unpriv.withheld is not None
    assert summary_unpriv.blast_radius is not None
    assert [d.claim for d in summary_unpriv.blast_radius.dependents] == [claim_b]
    assert secret_lexeme not in summary_unpriv.model_dump_json()
    assert str(secret_value) not in summary_unpriv.model_dump_json()
    assert str(secret_value) not in render_review_summary(summary_unpriv)
    assert summary_unpriv.changes[0].change.after is None

    detailed_raw = service_review_playbill_proposal(
        instance, proposal_id=proposal_id, detail=True, access=unpriv
    )
    detailed_redacted = withhold_review_values(
        instance, detailed_raw.model_dump(mode="json"), unpriv
    )
    assert detailed_redacted.get("withheld") is not None
    assert detailed_redacted["blast_radius"]["dependents"][0]["claim"] == claim_b
    assert str(secret_value) not in str(detailed_redacted)
    assert secret_lexeme not in str(detailed_redacted["blast_radius"])

    # Privileged key holder sees both the unwithheld summary & detailed review (with secret_value)
    # and the same structural blast_radius.
    keyed = BodyAccessContext(
        principal_id="keyholder", can_read_body=True, can_read_restricted=True
    )
    summary_keyed = service_review_summary(instance, proposal_id=proposal_id, access=keyed)
    assert isinstance(summary_keyed, ProposalReviewSummary)
    assert summary_keyed.withheld is None
    assert str(secret_value) in summary_keyed.model_dump_json()
    assert summary_keyed.blast_radius is not None
    assert [d.claim for d in summary_keyed.blast_radius.dependents] == [claim_b]
    assert summary_keyed.changes[0].change.after == secret_value

    detailed_keyed_raw = service_review_playbill_proposal(
        instance, proposal_id=proposal_id, detail=True, access=keyed
    )
    detailed_keyed = withhold_review_values(
        instance, detailed_keyed_raw.model_dump(mode="json"), keyed
    )
    assert detailed_keyed.get("withheld") is None
    assert str(secret_value) in str(detailed_keyed)
    assert detailed_keyed["blast_radius"]["dependents"][0]["claim"] == claim_b


def test_explain_query_plan_has_no_temp_btree_and_hub_vm_steps_are_bounded() -> None:
    """Finding #1 & #4: zero TEMP B-TREE on all SQL plans, constant VM steps on 75 vs 7500 hubs."""

    from cruxible_core.service.discovery.blast_radius import (
        _DIRECT_CONSUMED_BY_TARGET_SQL,
        _DIRECT_REQUIRED_BY_TARGET_SQL,
        _DIRECT_UNRESOLVED_BY_DIGEST_SQL,
        _HAS_CONSUMED_CANDIDATES_SQL,
        _HAS_REQUIRED_CANDIDATES_SQL,
        _HAS_UNRESOLVED_DIGEST_CANDIDATES_SQL,
        _SUBJECT_CLAIMS_INDEXED_SQL,
    )

    def _measure_vm_steps(conn: sqlite3.Connection, fn: object) -> tuple[object, int]:
        steps = 0

        def _cb() -> int:
            nonlocal steps
            steps += 1
            return 0

        conn.set_progress_handler(_cb, 1)
        try:
            res = fn()  # type: ignore[operator]
        finally:
            conn.set_progress_handler(None, 0)
        return res, steps

    conn = _make_db()
    plans = [
        conn.execute(
            f"EXPLAIN QUERY PLAN {_DIRECT_REQUIRED_BY_TARGET_SQL}", ("Claim:A",)
        ).fetchall(),
        conn.execute(
            f"EXPLAIN QUERY PLAN {_DIRECT_CONSUMED_BY_TARGET_SQL}", ("Claim:A",)
        ).fetchall(),
        conn.execute(
            f"EXPLAIN QUERY PLAN {_DIRECT_UNRESOLVED_BY_DIGEST_SQL}", ("sha256:0",)
        ).fetchall(),
        conn.execute(
            f"EXPLAIN QUERY PLAN {_HAS_REQUIRED_CANDIDATES_SQL}", ("Claim:A", 64)
        ).fetchall(),
        conn.execute(
            f"EXPLAIN QUERY PLAN {_HAS_CONSUMED_CANDIDATES_SQL}", ("Claim:A", 64)
        ).fetchall(),
        conn.execute(
            f"EXPLAIN QUERY PLAN {_HAS_UNRESOLVED_DIGEST_CANDIDATES_SQL}", ("sha256:0", 64)
        ).fetchall(),
        conn.execute(
            f"EXPLAIN QUERY PLAN {_SUBJECT_CLAIMS_INDEXED_SQL}", ("subjects/d/a.json", 51)
        ).fetchall(),
    ]
    for plan in plans:
        rendered = " ".join(str(row) for row in plan)
        assert "TEMP B-TREE" not in rendered.upper(), rendered

    # Live hub fan-out: 75 vs 7,500 with max_nodes=5 -> identical bounded VM steps.
    live_steps: list[int] = []
    for fanout in (75, 7500):
        db = _make_db()
        _, dig_a = _add_claim(db, "CLM-HUB")
        for i in range(fanout):
            cid = f"CLM-L{i:05d}"
            _add_claim(db, cid, subject_kind="task", subject_id=f"t{i:05d}")
            _add_based_on(db, cid, "CLM-HUB", pinned_digest=dig_a)
        res, steps = _measure_vm_steps(
            db,
            lambda d=db: compute_blast_radius(
                d, [BlastRadiusSeed("CLM-HUB", "revised")], max_nodes=5
            ),
        )
        assert res is not None and len(res.dependents) == 5 and res.truncated is True  # type: ignore[attr-defined]
        assert res.truncated_reason == "node_limit"  # type: ignore[attr-defined]
        live_steps.append(steps)
    assert live_steps[1] <= live_steps[0] * 1.25 + 512, live_steps

    # Retired hub fan-out: 75 vs 7,500 -> both compute_blast_radius and has_live_dependents bounded.
    ret_steps: list[tuple[int, int]] = []
    for fanout in (75, 7500):
        db = _make_db()
        _, dig_a = _add_claim(db, "CLM-HUB")
        for i in range(fanout):
            cid = f"CLM-R{i:05d}"
            _add_claim(db, cid, subject_kind="task", subject_id=f"r{i:05d}", lifecycle="retired")
            _add_based_on(db, cid, "CLM-HUB", pinned_digest=dig_a)
        res, s_walk = _measure_vm_steps(
            db,
            lambda d=db: compute_blast_radius(
                d,
                [BlastRadiusSeed("CLM-HUB", "inspected")],
                max_nodes=5,
                max_inspected=32,
                include_empty=False,
            ),
        )
        assert res is not None and res.dependents == ()  # type: ignore[attr-defined]
        assert res.truncated is True and res.truncated_reason == "scan_limit"  # type: ignore[attr-defined]
        has_dep, s_has = _measure_vm_steps(db, lambda d=db: has_live_dependents(d, "CLM-HUB"))
        # Conservative when > scan_limit (64) retired rows exist so card never false-negatives.
        assert has_dep is True
        ret_steps.append((s_walk, s_has))
    assert ret_steps[1][0] <= ret_steps[0][0] * 1.25 + 1024, ret_steps
    assert ret_steps[1][1] <= ret_steps[0][1] * 1.25 + 512, ret_steps

    # Subject with 75 vs 7,500 live Claims and 0 dependents -> bounded roots + truncated=True.
    subj_steps: list[int] = []
    for count in (75, 7500):
        db = _make_db()
        for i in range(count):
            _add_claim(
                db,
                f"CLM-S{i:05d}",
                subject_kind="decision",
                subject_id="mega",
                predicate=f"decision.f{i:05d}",
            )
        res, steps = _measure_vm_steps(
            db,
            lambda d=db: compute_subject_blast_radius(
                d, "subjects/decision/mega.json", max_nodes=5, max_roots=5
            ),
        )
        assert len(res.roots) == 5  # type: ignore[attr-defined]
        assert res.truncated is True  # type: ignore[attr-defined]
        assert res.truncated_reason == "root_limit"  # type: ignore[attr-defined]
        subj_steps.append(steps)
    assert subj_steps[1] <= subj_steps[0] * 1.25 + 512, subj_steps


def test_based_on_change_with_same_value_still_surfaces_blast_radius(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Finding #2: changing a Claim's based_on pins (e.g. based_on=[]) is a real revision."""

    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.proposals.summary import service_review_summary
    from cruxible_core.storage.cas import BodyAccessContext
    from tests.core_support._write_support import KIND, caller, seed_write_surface

    instance, _owner = seed_write_surface(tmp_path)
    access = BodyAccessContext(principal_id="reviewer", can_read_body=True)

    seed = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Establish A <- B <- C.",
                "changes": [
                    {"op": "create", "label": "a", "subject_kind": KIND, "key": "pin-a"},
                    {"op": "set", "subject": {"created": "a"}, "field": "status", "value": "ready"},
                    {"op": "create", "label": "b", "subject_kind": KIND, "key": "pin-b"},
                    {
                        "op": "set",
                        "subject": {"created": "b"},
                        "field": "status",
                        "value": "ready",
                        "based_on": ["a#status"],
                    },
                    {"op": "create", "label": "c", "subject_kind": KIND, "key": "pin-c"},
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
    assert seed.status == "accepted"
    claim_c = next(c.claim for c in seed.changes if c.subject == f"{KIND}/pin-c" and c.claim)
    assert claim_c is not None

    # Set B to its existing value "ready" with based_on=[]: removes B's pin to A.
    change = {
        "op": "set",
        "subject": f"{KIND}/pin-b",
        "field": "status",
        "value": "ready",
        "based_on": [],
    }
    dry = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {"because": "Drop B's based_on pin.", "dry_run": True, "changes": [change]}
        ),
        caller=caller(),
    )
    assert dry.blast_radius is not None
    assert [d.claim for d in dry.blast_radius.dependents] == [claim_c]

    pending = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {"because": "Drop B's based_on pin.", "accept": "never", "changes": [change]}
        ),
        caller=caller(),
    )
    assert pending.blast_radius is not None and pending.proposal is not None
    assert [d.claim for d in pending.blast_radius.dependents] == [claim_c]

    summary = service_review_summary(
        instance, proposal_id=pending.proposal.proposal_id, access=access
    )
    assert summary.blast_radius is not None
    assert [d.claim for d in summary.blast_radius.dependents] == [claim_c]

    accepted = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {"because": "Drop B's based_on pin.", "changes": [change]}
        ),
        caller=caller(),
    )
    assert accepted.status == "accepted"
    assert accepted.blast_radius is not None
    assert [d.claim for d in accepted.blast_radius.dependents] == [claim_c]


def test_same_batch_new_dependent_and_subject_retirement_stay_consistent(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Findings #3, #5, #6: same-batch revision+dependent, Subject retirement with_claims,
    and intra-Subject based_on dependents."""

    from cruxible_client.contracts.get_reads import GetRequest
    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.discovery.get import service_playbill_get
    from cruxible_core.service.proposals.summary import service_review_summary
    from cruxible_core.storage.cas import BodyAccessContext
    from tests.core_support._write_support import KIND, caller, seed_write_surface

    instance, _owner = seed_write_surface(tmp_path)
    access = BodyAccessContext(principal_id="reviewer", can_read_body=True)

    # Finding #6: intra-Subject dependent (wi-1.title based_on wi-1.status).
    intra = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Create intra-subject dependency.",
                "changes": [
                    {"op": "create", "label": "w1", "subject_kind": KIND, "key": "intra-1"},
                    {
                        "op": "set",
                        "subject": {"created": "w1"},
                        "field": "status",
                        "value": "ready",
                    },
                    {
                        "op": "set",
                        "subject": {"created": "w1"},
                        "field": "title",
                        "value": "Ready title",
                        "based_on": ["w1#status"],
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert intra.status == "accepted"
    status_id = next(c.claim for c in intra.changes if c.field == "status")
    title_id = next(c.claim for c in intra.changes if c.field == "title")
    assert status_id and title_id

    claim_deps = service_playbill_get(
        instance, request=GetRequest(ref=status_id, detail="dependents"), access=access
    )
    subj_deps = service_playbill_get(
        instance, request=GetRequest(ref=f"{KIND}/intra-1", detail="dependents"), access=access
    )
    assert claim_deps.dependents is not None and subj_deps.dependents is not None
    assert [d.claim for d in claim_deps.dependents.dependents] == [title_id]
    assert [d.claim for d in subj_deps.dependents.dependents] == [title_id]

    # Finding #3: revise A and create B pinned to A's revision in the SAME batch.
    base_a = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed standalone A.",
                "changes": [
                    {"op": "create", "label": "a", "subject_kind": KIND, "key": "batch-a"},
                    {"op": "set", "subject": {"created": "a"}, "field": "status", "value": "ready"},
                ],
            }
        ),
        caller=caller(),
    )
    assert base_a.status == "accepted"
    claim_a = next(c.claim for c in base_a.changes if c.field == "status")
    assert claim_a is not None

    same_batch_changes = [
        {"op": "set", "subject": f"{KIND}/batch-a", "field": "status", "value": "done"},
        {"op": "create", "label": "b", "subject_kind": KIND, "key": "batch-b"},
        {
            "op": "set",
            "subject": {"created": "b"},
            "field": "status",
            "value": "ready",
            "based_on": [f"{KIND}/batch-a#status"],
        },
    ]
    dry_batch = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {"because": "Revise A + add B.", "dry_run": True, "changes": same_batch_changes}
        ),
        caller=caller(),
    )
    assert dry_batch.blast_radius is None

    acc_batch = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {"because": "Revise A + add B.", "changes": same_batch_changes}
        ),
        caller=caller(),
    )
    assert acc_batch.status == "accepted"
    assert acc_batch.blast_radius is None
    claim_b = next(c.claim for c in acc_batch.changes if c.subject == f"{KIND}/batch-b" and c.claim)
    assert claim_b is not None

    immediate = service_playbill_get(
        instance, request=GetRequest(ref=claim_a, detail="dependents"), access=access
    )
    assert immediate.dependents is not None
    assert [(d.claim, d.already_stale) for d in immediate.dependents.dependents] == [
        (claim_b, False)
    ]

    # Finding #5: retiring Subject batch-a with_claims=True keeps already_stale=False across
    # dry run, pending, review summary, AND accepted write.
    retire_change = {"op": "retire", "target": f"{KIND}/batch-a", "with_claims": True}
    dry_ret = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {"because": "Retire batch-a.", "dry_run": True, "changes": [retire_change]}
        ),
        caller=caller(),
    )
    assert dry_ret.blast_radius is not None
    assert [(d.claim, d.already_stale) for d in dry_ret.blast_radius.dependents] == [
        (claim_b, False)
    ]

    pend_ret = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {"because": "Retire batch-a.", "accept": "never", "changes": [retire_change]}
        ),
        caller=caller(),
    )
    assert pend_ret.blast_radius is not None and pend_ret.proposal is not None
    assert [(d.claim, d.already_stale) for d in pend_ret.blast_radius.dependents] == [
        (claim_b, False)
    ]

    sum_ret = service_review_summary(
        instance, proposal_id=pend_ret.proposal.proposal_id, access=access
    )
    assert sum_ret.blast_radius is not None
    assert [(d.claim, d.already_stale) for d in sum_ret.blast_radius.dependents] == [
        (claim_b, False)
    ]

    acc_ret = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {"because": "Retire batch-a.", "changes": [retire_change]}
        ),
        caller=caller(),
    )
    assert acc_ret.status == "accepted"
    assert acc_ret.blast_radius is not None
    assert [(d.claim, d.already_stale) for d in acc_ret.blast_radius.dependents] == [
        (claim_b, False)
    ]


def test_digest_only_legacy_dependent_survives_premise_revision() -> None:
    """Finding #7: unresolved consumed_claim_input pinned to rev 1 is still found after rev 2+."""

    conn = _make_db()
    dig_v1 = "sha256:" + "1" * 64
    dig_v2 = "sha256:" + "2" * 64
    dig_v3 = "sha256:" + "3" * 64
    _add_claim(conn, "CLM-A", revision=3, digest=dig_v3)
    conn.execute("UPDATE claims SET predecessor_digest=? WHERE identity='Claim:CLM-A'", (dig_v2,))
    _add_claim(conn, "CLM-LEG1", subject_kind="task", subject_id="leg1")
    _add_claim(conn, "CLM-LEG2", subject_kind="task", subject_id="leg2")
    _add_consumed_input(conn, "CLM-LEG1", None, pinned_digest=dig_v1)
    _add_consumed_input(conn, "CLM-LEG2", None, pinned_digest=dig_v2)

    # Predecessor digest works even without a history lookup callback.
    assert has_live_dependents(conn, "CLM-A")
    br_pred = compute_blast_radius(conn, [BlastRadiusSeed("CLM-A", "inspected")])
    assert br_pred is not None
    assert [(d.claim, d.already_stale) for d in br_pred.dependents] == [("CLM-LEG2", True)]

    # With history prior_digests callback, rev 1 digest is also found and marked already_stale.
    def _history(identity: str) -> tuple[str, ...]:
        return (dig_v3, dig_v2, dig_v1) if identity == "Claim:CLM-A" else ()

    assert has_live_dependents(conn, "CLM-A", prior_digests=_history)
    br_all = compute_blast_radius(
        conn, [BlastRadiusSeed("CLM-A", "inspected")], prior_digests=_history
    )
    assert br_all is not None
    assert [(d.claim, d.already_stale) for d in br_all.dependents] == [
        ("CLM-LEG2", True),
        ("CLM-LEG1", True),
    ]


def test_legacy_cache_persists_once_ordinary_first_value_zero_binds_recompiled_and_qualifier(
    tmp_path,  # type: ignore[no-untyped-def]
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    """Findings #8, #9, #10, #11: legacy cache persistence, zero projection binds on ordinary
    first value, ProposalRecompiled blast_radius, and printable() qualifier escaping."""

    import json

    from cruxible_client.contracts.blast_radius import BlastRadius, BlastRadiusDependent
    from cruxible_client.contracts.get_text import blast_radius_lines
    from cruxible_client.contracts.recompilation import ProposalRecompiled
    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.proposals.summary import service_review_summary
    from cruxible_core.storage.cas import BodyAccessContext
    from tests.core_support._write_support import KIND, caller, seed_write_surface

    # Finding #11: qualifier control characters are escaped to a single line.
    br_qual = BlastRadius(
        dependents=(
            BlastRadiusDependent(
                claim="CLM-1",
                subject="task/a",
                field="status",
                predicate="task.status",
                qualifier="ok\nError: injected",
                role="assert",
                depth=1,
                via="CLM-0",
                root="CLM-0",
                edge_kind="based_on",
            ),
        ),
        direct_count=1,
        affected_subjects=("task/a",),
        affected_subject_count=1,
        max_depth_reached=1,
    )
    rendered_lines = blast_radius_lines(br_qual)
    assert len(rendered_lines) == 2
    assert "\n" not in rendered_lines[1]
    assert "\\n" in rendered_lines[1]

    instance, _owner = seed_write_surface(tmp_path)
    access = BodyAccessContext(principal_id="reviewer", can_read_body=True)

    # Finding #10: ordinary first value on an existing Subject does zero blast-radius binds
    # on warm summary reads.
    empty_subj = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Create empty Subject.",
                "changes": [{"op": "create", "label": "e", "subject_kind": KIND, "key": "empty-1"}],
            }
        ),
        caller=caller(),
    )
    assert empty_subj.status == "accepted"

    first_val = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Stage first status on existing Subject.",
                "accept": "never",
                "changes": [
                    {"op": "set", "subject": f"{KIND}/empty-1", "field": "status", "value": "ready"}
                ],
            }
        ),
        caller=caller(),
    )
    assert first_val.proposal is not None
    # Warm cold build first: raw slot target is retained for head-change invalidation,
    # while resolved snapshot at the current head is empty [].
    s1 = service_review_summary(instance, proposal_id=first_val.proposal.proposal_id, access=access)
    assert s1.blast_radius is None
    with sqlite3.connect(instance.proposal_review_projection_path()) as db:
        (meta_raw,) = db.execute("SELECT metadata FROM review_builds").fetchone()
        meta_parsed = json.loads(meta_raw)
        assert len(meta_parsed["blast_radius_targets"]) == 1
        assert meta_parsed["blast_radius_targets"][0]["kind"] == "slot"
        assert meta_parsed["blast_radius_resolved"] == []
        assert meta_parsed["blast_radius_resolved_at"] == instance.accepted_coordinate().git_oid

    # Spy on bind_accepted_projection inside proposal_blast_radius: ZERO binds on warm reads
    # at the same head.
    from cruxible_core.service.discovery import blast_radius as br_mod

    blast_binds = 0
    orig_br = br_mod.proposal_blast_radius

    def _spy_proposal_blast_radius(inst: object, targets: object, **kwargs: object) -> object:
        nonlocal blast_binds
        orig = inst.bind_accepted_projection  # type: ignore[attr-defined]

        def _counting_bind(*args: object, **kw: object) -> object:
            nonlocal blast_binds
            blast_binds += 1
            return orig(*args, **kw)

        with monkeypatch.context() as mp:
            mp.setattr(inst, "bind_accepted_projection", _counting_bind)
            return orig_br(inst, targets, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as mp:
        mp.setattr(br_mod, "proposal_blast_radius", _spy_proposal_blast_radius)
        s2 = service_review_summary(
            instance, proposal_id=first_val.proposal.proposal_id, access=access
        )
        assert s2.blast_radius is None
    assert blast_binds == 0

    # Finding #8: legacy review_builds row without blast_radius_targets persists on first read
    # and never rereads Git blobs on second warm read.
    chain = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed A <- B for legacy cache test.",
                "changes": [
                    {"op": "create", "label": "a", "subject_kind": KIND, "key": "leg-a"},
                    {"op": "set", "subject": {"created": "a"}, "field": "status", "value": "ready"},
                    {"op": "create", "label": "b", "subject_kind": KIND, "key": "leg-b"},
                    {
                        "op": "set",
                        "subject": {"created": "b"},
                        "field": "status",
                        "value": "ready",
                        "based_on": ["a#status"],
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert chain.status == "accepted"
    claim_b = next(c.claim for c in chain.changes if c.subject == f"{KIND}/leg-b" and c.claim)
    assert claim_b is not None

    staged = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Stage revision of leg-a.",
                "accept": "never",
                "changes": [
                    {"op": "set", "subject": f"{KIND}/leg-a", "field": "status", "value": "done"}
                ],
            }
        ),
        caller=caller(),
    )
    assert staged.proposal is not None
    pid = staged.proposal.proposal_id
    # Build cache, then strip blast_radius_targets to simulate a pre-0.7.0 row.
    service_review_summary(instance, proposal_id=pid, access=access)
    with sqlite3.connect(instance.proposal_review_projection_path()) as db:
        row = db.execute("SELECT candidate, metadata FROM review_builds").fetchall()
        for cand_key, meta_raw in row:
            meta = json.loads(meta_raw)
            if "blast_radius_targets" in meta:
                meta.pop("blast_radius_targets")
                db.execute(
                    "UPDATE review_builds SET metadata=? WHERE candidate=?",
                    (json.dumps(meta), cand_key),
                )
    # First read backfills & persists.
    r_first = service_review_summary(instance, proposal_id=pid, access=access)
    assert r_first.blast_radius is not None
    assert [d.claim for d in r_first.blast_radius.dependents] == [claim_b]

    # Second read must NOT touch blobs_at or proposal_blobs.
    def _forbid(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("legacy cache reread Git blobs on second warm request")

    with monkeypatch.context() as mp:
        mp.setattr(instance, "blobs_at", _forbid)
        mp.setattr(instance, "proposal_blobs", _forbid)
        r_second = service_review_summary(instance, proposal_id=pid, access=access)
    assert r_second.blast_radius is not None
    assert [d.claim for d in r_second.blast_radius.dependents] == [claim_b]

    # Finding #9: ProposalRecompiled awaiting_approval branch still populates blast_radius.
    head_coord = instance.accepted_coordinate()
    from cruxible_client.contracts.projection import AcceptedCoordinate

    def _fake_activate(*_args: object, **_kwargs: object) -> ProposalRecompiled:
        return ProposalRecompiled(
            source_proposal_id="sha256:" + "a" * 64,
            proposal_id=pid,
            candidate_digest="sha256:" + "b" * 64,
            members_identical=False,
            accepted_coordinate=AcceptedCoordinate(
                git_oid=head_coord.git_oid,
                semantic_root=head_coord.semantic_root,
                generation_root=head_coord.generation_root,
                compiler_digest=head_coord.compiler.rule_digest,
            ),
            status="pending_review",
        )

    with monkeypatch.context() as mp:
        mp.setattr(
            "cruxible_core.service.authoring.documents.service_activate_playbill_proposal",
            _fake_activate,
        )
        recompiled = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {
                    "because": "Revise leg-a hitting recompile.",
                    "changes": [
                        {
                            "op": "set",
                            "subject": f"{KIND}/leg-a",
                            "field": "status",
                            "value": "done",
                        }
                    ],
                }
            ),
            caller=caller(),
        )
    assert recompiled.status == "awaiting_approval"
    assert recompiled.blast_radius is not None
    assert [d.claim for d in recompiled.blast_radius.dependents] == [claim_b]


def test_r2_f1_recompiled_accepted_write_computes_radius_on_successor_base(
    tmp_path,  # type: ignore[no-untyped-def]
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    """Round 2 F1: when a concurrent write adds ``late based_on prem`` between submit and
    activation, the recompiled accepted write reports ``late`` from the successor's hot base."""

    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.service.authoring import documents
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from tests.core_support._write_support import KIND, caller, seed_write_surface

    instance, _owner = seed_write_surface(tmp_path)
    seed = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed prem with no dependents yet.",
                "changes": [
                    {"op": "create", "label": "p", "subject_kind": KIND, "key": "f1-prem"},
                    {"op": "set", "subject": {"created": "p"}, "field": "status", "value": "ready"},
                ],
            }
        ),
        caller=caller(),
    )
    assert seed.status == "accepted"
    prem_claim = next(c.claim for c in seed.changes if c.subject == f"{KIND}/f1-prem" and c.claim)
    assert prem_claim is not None

    orig_activate = documents.service_activate_playbill_proposal
    injected: list[str] = []

    def _race_then_activate(inst, **kwargs):  # type: ignore[no-untyped-def]
        if not injected:
            injected.append("pending")
            late_out = service_playbill_write(
                inst,
                request=WriteRequest.model_validate(
                    {
                        "because": "Concurrent write adds late dependent on f1-prem.",
                        "changes": [
                            {"op": "create", "label": "l", "subject_kind": KIND, "key": "f1-late"},
                            {
                                "op": "set",
                                "subject": {"created": "l"},
                                "field": "status",
                                "value": "ready",
                                "based_on": [prem_claim],
                            },
                        ],
                    }
                ),
                caller=caller(),
            )
            assert late_out.status == "accepted"
            late_cid = next(
                c.claim for c in late_out.changes if c.subject == f"{KIND}/f1-late" and c.claim
            )
            assert late_cid is not None
            injected[0] = late_cid
        return orig_activate(inst, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(documents, "service_activate_playbill_proposal", _race_then_activate)
        accepted = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {
                    "because": "Revise f1-prem while racing against late dependent.",
                    "changes": [
                        {
                            "op": "set",
                            "subject": f"{KIND}/f1-prem",
                            "field": "status",
                            "value": "done",
                        }
                    ],
                }
            ),
            caller=caller(),
        )

    assert injected and injected[0] != "pending"
    assert accepted.status == "accepted"
    assert accepted.blast_radius is not None
    assert [d.claim for d in accepted.blast_radius.dependents] == [injected[0]]


def test_r2_f2_warm_summary_invalidates_slot_occupancy_when_head_moves(
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """Round 2 F2: warm summary re-resolves cached slot targets once accepted head advances."""

    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.proposals.review import service_review_playbill_proposal
    from cruxible_core.service.proposals.summary import service_review_summary
    from cruxible_core.storage.cas import BodyAccessContext
    from tests.core_support._write_support import KIND, caller, seed_write_surface

    instance, _owner = seed_write_surface(tmp_path)
    access = BodyAccessContext(principal_id="reviewer", can_read_body=True)

    created = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Create empty Subject for slot occupancy race.",
                "changes": [{"op": "create", "label": "s", "subject_kind": KIND, "key": "f2-slot"}],
            }
        ),
        caller=caller(),
    )
    assert created.status == "accepted"

    staged = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Stage contending value on empty slot.",
                "accept": "never",
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/f2-slot",
                        "field": "status",
                        "value": "done",
                        "contend": True,
                    }
                ],
            }
        ),
        caller=caller(),
    )
    assert staged.status == "awaiting_approval" and staged.proposal is not None
    pid = staged.proposal.proposal_id

    # Read summary once while slot is empty -> None.
    s_before = service_review_summary(instance, proposal_id=pid, access=access)
    assert s_before.blast_radius is None

    # Accept an incumbent and a downstream Claim depending on it.
    inc = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Occupy f2-slot and add dependent.",
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/f2-slot",
                        "field": "status",
                        "value": "ready",
                    },
                    {"op": "create", "label": "d", "subject_kind": KIND, "key": "f2-dep"},
                    {
                        "op": "set",
                        "subject": {"created": "d"},
                        "field": "status",
                        "value": "ready",
                        "based_on": [f"{KIND}/f2-slot#status"],
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert inc.status == "accepted"
    dep_claim = next(c.claim for c in inc.changes if c.subject == f"{KIND}/f2-dep" and c.claim)
    assert dep_claim is not None

    # Warm summary at the new head MUST agree with detailed review.
    s_after = service_review_summary(instance, proposal_id=pid, access=access)
    d_after = service_review_playbill_proposal(
        instance, proposal_id=pid, detail=True, access=access
    )
    assert s_after.blast_radius is not None
    assert d_after.blast_radius is not None
    assert [d.claim for d in s_after.blast_radius.dependents] == [dep_claim]
    assert [d.claim for d in d_after.blast_radius.dependents] == [dep_claim]


def test_r2_f5_and_f7_mixed_unchanged_batch_and_identical_pins_stay_consistent(
    tmp_path,  # type: ignore[no-untyped-def]
) -> None:
    """Round 2 F5 & F7: mixed changed+unchanged batches exclude unchanged roots on accept,
    and repeating identical ``based_on`` pins with fresh rationale warns on zero surfaces."""

    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.proposals.review import service_review_playbill_proposal
    from cruxible_core.service.proposals.summary import service_review_summary
    from cruxible_core.storage.cas import BodyAccessContext
    from tests.core_support._write_support import KIND, caller, seed_write_surface

    instance, _owner = seed_write_surface(tmp_path)
    access = BodyAccessContext(principal_id="reviewer", can_read_body=True)

    # F5: p1 <- d1, p2 <- d2. Restate unpinned p1 with original rationale + based_on=[] while
    # revising p2. Only d2 may appear on dry-run, pending, review, AND accepted.
    orig_rationale = "Original rationale for p1."
    s1 = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": orig_rationale,
                "changes": [
                    {"op": "create", "label": "p1", "subject_kind": KIND, "key": "f5-p1"},
                    {
                        "op": "set",
                        "subject": {"created": "p1"},
                        "field": "status",
                        "value": "ready",
                    },
                    {"op": "create", "label": "d1", "subject_kind": KIND, "key": "f5-d1"},
                    {
                        "op": "set",
                        "subject": {"created": "d1"},
                        "field": "status",
                        "value": "ready",
                        "based_on": ["p1#status"],
                    },
                    {"op": "create", "label": "p2", "subject_kind": KIND, "key": "f5-p2"},
                    {
                        "op": "set",
                        "subject": {"created": "p2"},
                        "field": "status",
                        "value": "ready",
                    },
                    {"op": "create", "label": "d2", "subject_kind": KIND, "key": "f5-d2"},
                    {
                        "op": "set",
                        "subject": {"created": "d2"},
                        "field": "status",
                        "value": "ready",
                        "based_on": ["p2#status"],
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert s1.status == "accepted"
    claim_d2 = next(c.claim for c in s1.changes if c.subject == f"{KIND}/f5-d2" and c.claim)
    assert claim_d2 is not None

    mixed_payload = {
        "because": orig_rationale,
        "changes": [
            {
                "op": "set",
                "subject": f"{KIND}/f5-p1",
                "field": "status",
                "value": "ready",
                "based_on": [],
            },
            {"op": "set", "subject": f"{KIND}/f5-p2", "field": "status", "value": "done"},
        ],
    }
    dry = service_playbill_write(
        instance,
        request=WriteRequest.model_validate({**mixed_payload, "dry_run": True}),
        caller=caller(),
    )
    assert dry.blast_radius is not None
    assert [d.claim for d in dry.blast_radius.dependents] == [claim_d2]

    pending = service_playbill_write(
        instance,
        request=WriteRequest.model_validate({**mixed_payload, "accept": "never"}),
        caller=caller(),
    )
    assert pending.proposal is not None and pending.blast_radius is not None
    assert [d.claim for d in pending.blast_radius.dependents] == [claim_d2]

    accepted = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(mixed_payload),
        caller=caller(),
    )
    assert accepted.status == "accepted"
    assert accepted.changes[0].already_live is True
    assert accepted.blast_radius is not None
    assert [d.claim for d in accepted.blast_radius.dependents] == [claim_d2]

    # F7: A <- B <- C. Restate B's value and exact pin [A] with a fresh rationale.
    # Dry-run, pending, summary, detailed review, and accepted must ALL omit blast_radius.
    chain = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Establish A <- B <- C for F7.",
                "changes": [
                    {"op": "create", "label": "a", "subject_kind": KIND, "key": "f7-a"},
                    {"op": "set", "subject": {"created": "a"}, "field": "status", "value": "ready"},
                    {"op": "create", "label": "b", "subject_kind": KIND, "key": "f7-b"},
                    {
                        "op": "set",
                        "subject": {"created": "b"},
                        "field": "status",
                        "value": "ready",
                        "based_on": ["a#status"],
                    },
                    {"op": "create", "label": "c", "subject_kind": KIND, "key": "f7-c"},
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
    assert chain.status == "accepted"
    claim_a = next(c.claim for c in chain.changes if c.subject == f"{KIND}/f7-a" and c.claim)
    assert claim_a is not None

    restate_same_pin = {
        "because": "Fresh rationale restating B with identical pin to A.",
        "changes": [
            {
                "op": "set",
                "subject": f"{KIND}/f7-b",
                "field": "status",
                "value": "ready",
                "based_on": [claim_a],
            }
        ],
    }
    f7_dry = service_playbill_write(
        instance,
        request=WriteRequest.model_validate({**restate_same_pin, "dry_run": True}),
        caller=caller(),
    )
    assert f7_dry.blast_radius is None

    f7_pending = service_playbill_write(
        instance,
        request=WriteRequest.model_validate({**restate_same_pin, "accept": "never"}),
        caller=caller(),
    )
    assert f7_pending.proposal is not None
    assert f7_pending.blast_radius is None
    f7_summary = service_review_summary(
        instance, proposal_id=f7_pending.proposal.proposal_id, access=access
    )
    assert f7_summary.blast_radius is None
    f7_detail = service_review_playbill_proposal(
        instance, proposal_id=f7_pending.proposal.proposal_id, detail=True, access=access
    )
    assert f7_detail.blast_radius is None

    f7_accepted = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(restate_same_pin),
        caller=caller(),
    )
    assert f7_accepted.status == "accepted"
    assert f7_accepted.blast_radius is None


def test_r2_f3_f4_f6_f8_f9_bounded_scans_incomplete_warnings_history_and_root_exclusion() -> None:
    """Round 2 F3, F4, F6, F8, F9: incomplete scans warn instead of false-negating,
    history lookup uses versions_by_path with bounded VM steps, non-Claim pins and retired
    slot claims stay O(budget), and >50 co-revised roots remain excluded."""

    from cruxible_client.contracts.blast_radius import BlastRadius
    from cruxible_client.contracts.get_reads import GetCoordinate, GetResult
    from cruxible_client.contracts.get_text import blast_radius_lines, render_get
    from cruxible_core.indexes.history.history_index import _SCHEMA as HISTORY_SCHEMA
    from cruxible_core.indexes.history.history_index import HistoryReader
    from cruxible_core.service.discovery.blast_radius import (
        PriorDigestsResult,
        live_slot_incumbents_bounded,
    )

    def _measure_vm_steps(conn: sqlite3.Connection, fn: object) -> tuple[object, int]:
        steps = 0

        def _tick() -> int:
            nonlocal steps
            steps += 1
            return 0

        conn.set_progress_handler(_tick, 1)
        try:
            res = fn()  # type: ignore[operator]
        finally:
            conn.set_progress_handler(None, 0)
        return res, steps

    # F3: 75 retired dependents before 1 live dependent -> card probe returns True (not False),
    # while <64 retired dependents with no live dependent still returns False.
    db_f3 = _make_db()
    _, dig_f3 = _add_claim(db_f3, "CLM-F3")
    for i in range(10):
        cid = f"CLM-A{i:04d}"
        _add_claim(db_f3, cid, subject_kind="task", subject_id=f"a{i:04d}", lifecycle="retired")
        _add_based_on(db_f3, cid, "CLM-F3", pinned_digest=dig_f3)
    assert has_live_dependents(db_f3, "CLM-F3") is False

    for i in range(10, 75):
        cid = f"CLM-A{i:04d}"
        _add_claim(db_f3, cid, subject_kind="task", subject_id=f"a{i:04d}", lifecycle="retired")
        _add_based_on(db_f3, cid, "CLM-F3", pinned_digest=dig_f3)
    _add_claim(db_f3, "CLM-ZLIVE", subject_kind="task", subject_id="zlive", lifecycle="live")
    _add_based_on(db_f3, "CLM-ZLIVE", "CLM-F3", pinned_digest=dig_f3)
    assert has_live_dependents(db_f3, "CLM-F3") is True

    # With 300 retired before 1 live and default scan budget (256), include_empty=False still
    # returns a truncated BlastRadius (never None), and CLI text never says "no live Claims depend".
    for i in range(75, 300):
        cid = f"CLM-A{i:04d}"
        _add_claim(db_f3, cid, subject_kind="task", subject_id=f"a{i:04d}", lifecycle="retired")
        _add_based_on(db_f3, cid, "CLM-F3", pinned_digest=dig_f3)
    br_incomplete = compute_blast_radius(
        db_f3, [BlastRadiusSeed("CLM-F3", "revised")], include_empty=False
    )
    assert br_incomplete is not None
    assert br_incomplete.dependents == ()
    assert br_incomplete.truncated is True
    assert br_incomplete.truncated_reason == "scan_limit"
    rendered_lines = "\n".join(blast_radius_lines(br_incomplete))
    assert "incomplete" in rendered_lines and "scan limit" in rendered_lines
    get_res = GetResult(
        ref="CLM-F3",
        kind="claim",
        detail="dependents",
        coordinate=GetCoordinate(git_oid="a" * 12, generation=1),
        evaluation_time="2026-12-01T00:00:00Z",
        dependents=br_incomplete,
    )
    get_text = render_get(get_res)
    assert "no live Claims depend" not in get_text
    assert "incomplete" in get_text and "scan limit" in get_text

    # F4: bounded versions_by_path lookup (zero TEMP B-TREE, flat VM steps at 60 vs 600 revs)
    # and revision-33 truncation propagation.
    hist_steps: list[int] = []
    for n_revs in (60, 600):
        hdb = sqlite3.connect(":memory:")
        hdb.executescript(HISTORY_SCHEMA)
        hdb.execute(
            "INSERT INTO accepted_generations(sequence,git_oid,semantic_root,generation_root,"
            "compiler_digest,schema_version,parent_sequence,candidate_digest,actor_id,"
            "source_record_path,source_record_digest) VALUES (0,?,?,?,'sha256:0',1,NULL,"
            "NULL,NULL,NULL,NULL)",
            ("0" * 40, "sha256:" + "0" * 64, "sha256:" + "0" * 64),
        )
        hdb.executemany(
            "INSERT INTO accepted_generations(sequence,git_oid,semantic_root,generation_root,"
            "compiler_digest,schema_version,parent_sequence,candidate_digest,actor_id,"
            "source_record_path,source_record_digest) VALUES (?,?,?,?,?,1,?,?,'a','p',?)",
            [
                (
                    seq,
                    f"{seq:040x}",
                    f"sha256:{seq:064x}",
                    f"sha256:{seq:064x}",
                    "sha256:0",
                    seq - 1,
                    f"sha256:{seq:064x}",
                    f"sha256:{seq:064x}",
                )
                for seq in range(1, n_revs + 1)
            ],
        )
        hdb.executemany(
            "INSERT INTO artifact_versions(identity,artifact_digest,occurrence_sequence,path,"
            "predecessor_digest,artifact_revision) VALUES (?,?,?,?,?,?)",
            [
                (
                    "Claim:CLM-HIST",
                    f"sha256:{seq:064x}",
                    seq,
                    "claims/CLM-HIST.json",
                    None if seq == 1 else f"sha256:{seq - 1:064x}",
                    seq,
                )
                for seq in range(1, n_revs + 1)
            ],
        )
        plan = hdb.execute(
            "EXPLAIN QUERY PLAN SELECT artifact_digest, identity FROM artifact_versions "
            "INDEXED BY versions_by_path WHERE path=? AND occurrence_sequence<=? "
            "ORDER BY occurrence_sequence DESC LIMIT ?",
            ("claims/CLM-HIST.json", n_revs, 33),
        ).fetchall()
        assert "TEMP B-TREE" not in " ".join(str(r) for r in plan).upper(), plan
        reader = HistoryReader(hdb, sequence=n_revs)
        (digs, trunc), steps = _measure_vm_steps(
            hdb,
            lambda r=reader: r.recent_digests_by_path(
                "claims/CLM-HIST.json", identity="Claim:CLM-HIST", limit=32
            ),
        )  # type: ignore[misc]
        assert len(digs) == 32 and trunc is True
        hist_steps.append(steps)
        hdb.close()
    assert hist_steps[1] <= hist_steps[0] * 1.25 + 256, hist_steps

    # Revision 33 with truncated prior digests propagates scan_limit & conservative card hint.
    db_f4 = _make_db()
    _add_claim(db_f4, "CLM-R33", revision=33, digest="sha256:" + "3" * 64)

    def _trunc_lookup(_ident: str) -> PriorDigestsResult:
        return PriorDigestsResult(digests=("sha256:" + "2" * 64,), truncated=True)

    br_f4 = compute_blast_radius(
        db_f4,
        [BlastRadiusSeed("CLM-R33", "revised")],
        include_empty=False,
        prior_digests=_trunc_lookup,
    )
    assert br_f4 is not None and br_f4.truncated is True and br_f4.truncated_reason == "scan_limit"
    assert has_live_dependents(db_f4, "CLM-R33", revision=33, prior_digests=_trunc_lookup) is True

    # F6: non-Claim source pins (Subject:...) do not blow up VM steps at 75 vs 7,500.
    nc_steps: list[tuple[int, int]] = []
    for n_subj in (75, 7500):
        db_f6 = _make_db()
        _, dig_f6 = _add_claim(db_f6, "CLM-NC")
        db_f6.executemany(
            "INSERT INTO pins(source_identity,edge_kind,ordinal,target_identity,target_digest,"
            "resolution_status,pin_role) VALUES (?,'required_pin',0,'Claim:CLM-NC',?,'resolved',?)",
            [(f"Subject:task/s-{i:05d}", dig_f6, BASED_ON_CLAIM_PIN_ROLE) for i in range(n_subj)],
        )
        res_f6, s_w = _measure_vm_steps(
            db_f6,
            lambda d=db_f6: compute_blast_radius(
                d, [BlastRadiusSeed("CLM-NC", "inspected")], max_inspected=1, include_empty=True
            ),
        )
        assert isinstance(res_f6, BlastRadius) and res_f6.dependents == () and not res_f6.truncated
        has_f6, s_h = _measure_vm_steps(db_f6, lambda d=db_f6: has_live_dependents(d, "CLM-NC"))
        assert has_f6 is False
        nc_steps.append((s_w, s_h))
    assert nc_steps[1][0] <= nc_steps[0][0] * 1.25 + 256, nc_steps
    assert nc_steps[1][1] <= nc_steps[0][1] * 1.25 + 256, nc_steps

    # F8: 51 co-revised roots where seed #51 depends on seed #1 -> seed #51 stays excluded.
    db_f8 = _make_db()
    seeds_f8: list[BlastRadiusSeed] = []
    _, dig_0 = _add_claim(db_f8, "CLM-R000", subject_id="r000")
    seeds_f8.append(BlastRadiusSeed("CLM-R000", "revised"))
    for i in range(1, 51):
        cid = f"CLM-R{i:03d}"
        _add_claim(db_f8, cid, subject_id=f"r{i:03d}")
        seeds_f8.append(BlastRadiusSeed(cid, "revised"))
    _add_based_on(db_f8, "CLM-R050", "CLM-R000", pinned_digest=dig_0)
    br_f8 = compute_blast_radius(db_f8, seeds_f8, max_roots=50, include_empty=False)
    assert br_f8 is not None
    assert len(br_f8.roots) == 50
    assert br_f8.truncated is True and br_f8.truncated_reason == "root_limit"
    assert "CLM-R050" not in [d.claim for d in br_f8.dependents]

    # F9: retired Claims on one (subject_path, predicate) are bounded in slot lookup.
    slot_steps: list[int] = []
    for n_ret in (300, 3000):
        db_f9 = _make_db()
        for i in range(n_ret):
            _add_claim(
                db_f9,
                f"CLM-SR{i:05d}",
                subject_kind="decision",
                subject_id="slot-hub",
                predicate="decision.choice",
                lifecycle="retired",
            )
        (incumbents, truncated), s_slot = _measure_vm_steps(
            db_f9,
            lambda d=db_f9: live_slot_incumbents_bounded(
                d,
                subject_path="subjects/decision/slot-hub.json",
                predicate="decision.choice",
                qualifier=None,
                scan_limit=64,
            ),
        )  # type: ignore[misc]
        assert incumbents == () and truncated is True
        slot_steps.append(s_slot)
    assert slot_steps[1] <= slot_steps[0] * 1.25 + 256, slot_steps


def test_r3_rebind_classified_role_pin_change_round2_cache_migration_and_full_approve_render(
    tmp_path,  # type: ignore[no-untyped-def]
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    """Round 3 findings:
    1. Same-value revision changing role + dropping based_on under revision_evidence='replace'
       (classified as 'rebind' in summary display) still reports downstream dependents.
    2. Round 2 cache row (blast_radius_targets=[] without blast_radius_resolved) rebuilds raw
       targets once when head moved and persists snapshot so the next read skips blobs.
    3. render_playbill_proposal_review (proposal approve --full) renders blast_radius lines.
    """

    import json

    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.proposals.review import (
        render_playbill_proposal_review,
        service_review_playbill_proposal,
    )
    from cruxible_core.service.proposals.summary import service_review_summary
    from cruxible_core.storage.cas import BodyAccessContext
    from tests.core_support._support import initialize_local
    from tests.core_support._write_support import (
        CLAIM_TYPES,
        KIND,
        caller,
        seed_write_vocabulary,
    )

    instance, _owner = initialize_local(tmp_path)
    replace_types = tuple(
        ct.model_copy(update={"revision_evidence": "replace"})
        if ct.predicate.endswith(".priority")
        else ct
        for ct in CLAIM_TYPES
    )
    seed_write_vocabulary(instance, claim_types=replace_types)
    access = BodyAccessContext(principal_id="reviewer", can_read_body=True)

    # 1. Seed A <- B (priority='high', role='observation') <- C.
    seed = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed A <- B <- C for role+pin change under replace evidence.",
                "changes": [
                    {"op": "create", "label": "a", "subject_kind": KIND, "key": "r3-a"},
                    {"op": "set", "subject": {"created": "a"}, "field": "status", "value": "ready"},
                    {"op": "create", "label": "b", "subject_kind": KIND, "key": "r3-b"},
                    {
                        "op": "set",
                        "subject": {"created": "b"},
                        "field": "priority",
                        "value": "high",
                        "role": "observation",
                        "based_on": ["a#status"],
                    },
                    {"op": "create", "label": "c", "subject_kind": KIND, "key": "r3-c"},
                    {
                        "op": "set",
                        "subject": {"created": "c"},
                        "field": "status",
                        "value": "ready",
                        "based_on": ["b#priority"],
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert seed.status == "accepted", seed
    claim_c = next(c.claim for c in seed.changes if c.subject == f"{KIND}/r3-c" and c.claim)
    assert claim_c is not None

    # Stage same value 'high' with role='normative', based_on=[] under revision_evidence='replace'.
    staged = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Upgrade B to normative and drop premise pin.",
                "accept": "never",
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/r3-b",
                        "field": "priority",
                        "value": "high",
                        "role": "normative",
                        "based_on": [],
                    }
                ],
            }
        ),
        caller=caller(),
    )
    assert staged.status == "awaiting_approval" and staged.proposal is not None
    assert staged.blast_radius is not None
    assert [d.claim for d in staged.blast_radius.dependents] == [claim_c]
    pid = staged.proposal.proposal_id

    summary = service_review_summary(instance, proposal_id=pid, access=access)
    assert summary.changes[0].change.op == "rebind"
    assert summary.blast_radius is not None
    assert [d.claim for d in summary.blast_radius.dependents] == [claim_c]

    detailed = service_review_playbill_proposal(
        instance, proposal_id=pid, detail=True, access=access
    )
    assert detailed.blast_radius is not None
    assert [d.claim for d in detailed.blast_radius.dependents] == [claim_c]

    # 3. Full approval confirmation (proposal approve --full) renders the blast radius and claim_c.
    full_confirm = render_playbill_proposal_review(detailed)  # type: ignore[arg-type]
    assert "Blast radius:" in full_confirm
    assert claim_c in full_confirm

    # 3b. Round 3 cache row (unversioned, both target lists empty [] from old rebind skip)
    # rebuilds once on first read and skips Git blob reads on the second read.
    with sqlite3.connect(instance.proposal_review_projection_path()) as db:
        rows = db.execute("SELECT candidate, metadata FROM review_builds").fetchall()
        for cand_key, meta_raw in rows:
            meta = json.loads(meta_raw)
            meta["blast_radius_targets"] = []
            meta["blast_radius_resolved"] = []
            meta.pop("blast_radius_version", None)
            db.execute(
                "UPDATE review_builds SET metadata=? WHERE candidate=?",
                (json.dumps(meta), cand_key),
            )
    rebuilt_rebind = service_review_summary(instance, proposal_id=pid, access=access)
    assert rebuilt_rebind.blast_radius is not None
    assert [d.claim for d in rebuilt_rebind.blast_radius.dependents] == [claim_c]

    def _forbid_rebind(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("migrated rebind cache reread Git blobs on second warm request")

    with monkeypatch.context() as mp:
        mp.setattr(instance, "blobs_at", _forbid_rebind)
        mp.setattr(instance, "proposal_blobs", _forbid_rebind)
        warm_rebind = service_review_summary(instance, proposal_id=pid, access=access)
    assert warm_rebind.blast_radius is not None
    assert [d.claim for d in warm_rebind.blast_radius.dependents] == [claim_c]

    # 2. Round 2 cache row (blast_radius_targets=[], no blast_radius_resolved) rebuilds once.
    empty_s = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Create empty Subject for Round 2 cache row test.",
                "changes": [{"op": "create", "label": "e", "subject_kind": KIND, "key": "r3-slot"}],
            }
        ),
        caller=caller(),
    )
    assert empty_s.status == "accepted"

    slot_prop = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Stage contending value on empty r3-slot.",
                "accept": "never",
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/r3-slot",
                        "field": "status",
                        "value": "done",
                        "contend": True,
                    }
                ],
            }
        ),
        caller=caller(),
    )
    assert slot_prop.proposal is not None
    slot_pid = slot_prop.proposal.proposal_id
    # Build cache, then rewrite metadata into the exact Round 2 shape.
    service_review_summary(instance, proposal_id=slot_pid, access=access)
    with sqlite3.connect(instance.proposal_review_projection_path()) as db:
        rows = db.execute("SELECT candidate, metadata FROM review_builds").fetchall()
        for cand_key, meta_raw in rows:
            meta = json.loads(meta_raw)
            if any(
                isinstance(t, dict) and t.get("kind") == "slot"
                for t in meta.get("blast_radius_targets", [])
            ):
                meta["blast_radius_targets"] = []
                meta.pop("blast_radius_resolved", None)
                meta.pop("blast_radius_resolved_at", None)
                meta.pop("blast_radius_slots_truncated", None)
                db.execute(
                    "UPDATE review_builds SET metadata=? WHERE candidate=?",
                    (json.dumps(meta), cand_key),
                )

    # Now occupy r3-slot and add a dependent.
    occ = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Occupy r3-slot and add dependent.",
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/r3-slot",
                        "field": "status",
                        "value": "ready",
                    },
                    {"op": "create", "label": "d", "subject_kind": KIND, "key": "r3-dep"},
                    {
                        "op": "set",
                        "subject": {"created": "d"},
                        "field": "status",
                        "value": "ready",
                        "based_on": [f"{KIND}/r3-slot#status"],
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert occ.status == "accepted"
    dep_id = next(c.claim for c in occ.changes if c.subject == f"{KIND}/r3-dep" and c.claim)
    assert dep_id is not None

    # First read migrates Round 2 row -> rebuilds raw targets and reports dep_id.
    migrated = service_review_summary(instance, proposal_id=slot_pid, access=access)
    assert migrated.blast_radius is not None
    assert [d.claim for d in migrated.blast_radius.dependents] == [dep_id]

    # Second read at same head must NOT touch blobs_at or proposal_blobs.
    def _forbid(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("migrated cache reread Git blobs on second warm request")

    with monkeypatch.context() as mp:
        mp.setattr(instance, "blobs_at", _forbid)
        mp.setattr(instance, "proposal_blobs", _forbid)
        warm = service_review_summary(instance, proposal_id=slot_pid, access=access)
    assert warm.blast_radius is not None
    assert [d.claim for d in warm.blast_radius.dependents] == [dep_id]


def test_compute_subject_field_blast_radius_isolates_field_and_uses_index() -> None:
    """Field-scoped blast radius walks only the target predicate and stays O(1) in other fields."""

    from cruxible_core.service.discovery.blast_radius import _SUBJECT_FIELD_CLAIMS_INDEXED_SQL

    conn = _make_db()
    plan = conn.execute(
        f"EXPLAIN QUERY PLAN {_SUBJECT_FIELD_CLAIMS_INDEXED_SQL}",
        ("subjects/decision/db.json", "decision.status", 51),
    ).fetchall()
    rendered_plan = " ".join(str(row) for row in plan).upper()
    assert "CLAIMS_BY_SUBJECT_PREDICATE" in rendered_plan, rendered_plan
    assert "TEMP B-TREE" not in rendered_plan, rendered_plan

    _, dig_status_1 = _add_claim(conn, "CLM-S1", predicate="decision.status")
    _, dig_status_2 = _add_claim(conn, "CLM-S2", predicate="decision.status")
    _, dig_title = _add_claim(conn, "CLM-T1", predicate="decision.title")
    _add_claim(conn, "CLM-S-RET", predicate="decision.status", lifecycle="retired")

    _add_claim(conn, "CLM-DEP-S1", subject_kind="task", subject_id="ts1")
    _add_based_on(conn, "CLM-DEP-S1", "CLM-S1", pinned_digest=dig_status_1)
    _add_claim(conn, "CLM-DEP-S2", subject_kind="task", subject_id="ts2")
    _add_based_on(conn, "CLM-DEP-S2", "CLM-S2", pinned_digest=dig_status_2)
    _add_claim(conn, "CLM-DEP-T1", subject_kind="task", subject_id="tt1")
    _add_based_on(conn, "CLM-DEP-T1", "CLM-T1", pinned_digest=dig_title)

    status_br = compute_subject_field_blast_radius(
        conn, "subjects/decision/db.json", "decision.status"
    )
    assert [r.claim for r in status_br.roots] == ["CLM-S1", "CLM-S2"]
    assert [d.claim for d in status_br.dependents] == ["CLM-DEP-S1", "CLM-DEP-S2"]

    title_br = compute_subject_field_blast_radius(
        conn, "subjects/decision/db.json", "decision.title"
    )
    assert [r.claim for r in title_br.roots] == ["CLM-T1"]
    assert [d.claim for d in title_br.dependents] == ["CLM-DEP-T1"]

    empty_br = compute_subject_field_blast_radius(
        conn, "subjects/decision/db.json", "decision.empty"
    )
    assert empty_br.roots == ()
    assert empty_br.dependents == ()
    assert empty_br.truncated is False

    # Wide Subject check: 75 vs 7,500 unrelated fields on the same Subject -> flat VM steps.
    def _measure_vm_steps(db: sqlite3.Connection) -> tuple[object, int]:
        steps = 0

        def _cb() -> int:
            nonlocal steps
            steps += 1
            return 0

        db.set_progress_handler(_cb, 1)
        try:
            res = compute_subject_field_blast_radius(
                db, "subjects/decision/mega.json", "decision.target"
            )
        finally:
            db.set_progress_handler(None, 0)
        return res, steps

    slot_steps: list[int] = []
    for count in (75, 7500):
        db = _make_db()
        _, dig = _add_claim(
            db,
            "CLM-TARGET",
            subject_kind="decision",
            subject_id="mega",
            predicate="decision.target",
        )
        _add_claim(db, "CLM-DEP", subject_kind="task", subject_id="d1")
        _add_based_on(db, "CLM-DEP", "CLM-TARGET", pinned_digest=dig)
        for i in range(count):
            _add_claim(
                db,
                f"CLM-U{i:05d}",
                subject_kind="decision",
                subject_id="mega",
                predicate=f"decision.other_{i:05d}",
            )
        res, steps = _measure_vm_steps(db)
        assert [d.claim for d in res.dependents] == ["CLM-DEP"]  # type: ignore[attr-defined]
        slot_steps.append(steps)
    assert slot_steps[1] <= slot_steps[0] * 1.25 + 512, slot_steps
