"""Factored review pages stay bounded and preserve exact template membership."""

from __future__ import annotations

import json
from collections import Counter
from types import SimpleNamespace

import pytest

from cruxible_client.contracts import ProposalReviewSummary
from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.errors import ProposalIntegrityError
from cruxible_client.contracts.proposal_models import OriginatingLine
from cruxible_client.contracts.proposal_summary import REVIEW_CHANGES_PAGE
from cruxible_client.contracts.refs import Ref
from cruxible_core.service.proposals.review import ProposalReview, service_review_playbill_proposal
from cruxible_core.service.proposals.summary import BATCH_SIZE
from cruxible_core.storage.cas import BodyAccessContext
from tests.test_procedures import test_claims_terminal as claims
from tests.test_procedures import test_procedure_proposal_delivery as delivery

ACCESS = BodyAccessContext(principal_id="test", can_read_body=True)


def _review(instance, proposal_id, **options):
    options.setdefault("access", ACCESS)
    return service_review_playbill_proposal(instance, proposal_id=proposal_id, **options)


def test_thousand_item_summary_is_small_exact_and_warm_reads_are_bounded(tmp_path, monkeypatch):
    original_contract = claims.file_contract

    def roomy():
        contract = original_contract()
        return contract.model_copy(
            update={
                "selection_budget": contract.selection_budget.model_copy(
                    update={"max_bytes": 1 << 20}
                )
            }
        )

    monkeypatch.setattr(claims, "file_contract", roomy)
    instance, root = claims.claims_world(
        tmp_path, {"entries": [{"id": "watched", "status": "open"}]}
    )
    from cruxible_client.contracts.authoring.inputs import ProcedureRuntimePolicyInput
    from cruxible_client.contracts.procedure_runtime_policy import ProcedureRuntimePolicy
    from tests.support.operation_world import author

    author(
        instance,
        ProcedureRuntimePolicyInput(
            kind="procedure_runtime_policy",
            procedure_runtime_policy=ProcedureRuntimePolicy(
                provider_output_bytes_cap=16 << 20, result_bytes_cap=16 << 20
            ),
        ),
        name="large-review-budget",
    )
    spec = claims.claims_spec()
    spec = spec.model_copy(
        update={
            "hard_caps": spec.hard_caps.model_copy(
                update={"result_bytes": 16 << 20, "capture_bytes": 16 << 20}
            )
        }
    )
    terminal = spec.steps[-1]
    terminal = terminal.model_copy(
        update={
            "subject": terminal.subject.model_copy(update={"key": {"cve_id": "watched"}}),
            "claims": (
                terminal.claims[0].model_copy(
                    update={"qualifier": Ref(root="item", path=("key", "cve_id"))}
                ),
            ),
        }
    )
    spec = spec.model_copy(update={"steps": (*spec.steps[:-1], terminal)})
    claims.install(instance, spec)
    (root / "data/doc.json").write_text(
        json.dumps({"entries": [{"id": f"row-{i:04}", "status": "open"} for i in range(1000)]})
    )
    state = claims.run(instance, root)
    assert state.status == "succeeded", state.terminal.model_dump_json(indent=2)
    proposal_id = state.terminal_egress[0].proposal_id
    full = _review(instance, proposal_id, detail=True)
    assert isinstance(full, ProposalReview)
    assert len(full.members) == 1000
    before_size = len(full.model_dump_json().encode())
    # Summary construction cannot call the full-review builder or read all blobs at once.
    from cruxible_core.service.proposals import review as review_module

    monkeypatch.setattr(
        review_module, "_review_members", lambda *_a, **_k: pytest.fail("full review materialized")
    )
    original = instance.proposal_blobs
    reads = []

    def bounded(tree, paths, **kwargs):
        reads.append(len(paths))
        assert len(paths) <= BATCH_SIZE
        return original(tree, paths, **kwargs)

    monkeypatch.setattr(instance, "proposal_blobs", bounded)
    summary = _review(instance, proposal_id)
    assert isinstance(summary, ProposalReviewSummary)
    assert summary.counts.created == 1000
    assert summary.group_count == 1
    (group,) = summary.groups
    assert group.counts.created == len(full.members)
    assert summary.subject_kinds[claims.KIND].created == 1000
    assert group.template == 0 and group.node == "write"
    assert group.shared_fields["after.predicate"].value == claims.PREDICATE
    assert "after.qualifier" in group.varying_columns
    assert all("predicate" not in row.after for row in group.rows)
    summary_size = len(summary.model_dump_json().encode())
    assert summary_size < 32_000
    assert summary_size * 100 < before_size
    assert reads and max(reads) <= BATCH_SIZE
    # The reviewer's view is paged too: one page of changes and the counts per field.
    assert summary.change_count == 1000
    assert len(summary.changes) == REVIEW_CHANGES_PAGE == summary.changes_next
    (count,) = summary.change_counts
    assert count.subject_kind == claims.KIND and count.count == 1000
    rendered = str(summary)
    assert f"Values (1000; showing {REVIEW_CHANGES_PAGE}):" in rendered
    assert f"More values: --changes-from {REVIEW_CHANGES_PAGE}" in rendered
    assert "Values by kind and field:" in rendered
    # Warm paging must not decode the candidate or read any proposal member.
    monkeypatch.setattr(
        type(instance.proposal_evidence()),
        "read_candidate",
        lambda *_a, **_k: pytest.fail("warm candidate read"),
    )
    monkeypatch.setattr(instance, "proposal_blobs", lambda *_a, **_k: pytest.fail("warm blob read"))
    next_page = _review(
        instance, proposal_id, summary_group=group.group, rows_after=group.next_cursor
    )
    assert {r.path for r in next_page.groups[0].rows}.isdisjoint(r.path for r in group.rows)
    expected = sorted(m.path for m in full.members)
    assert [r.path for r in next_page.groups[0].rows] == expected[5:10]
    assert next_page.groups[0].counts == group.counts
    later = _review(instance, proposal_id, changes_from=summary.changes_next, groups=False)
    assert later.groups == () and later.group_count == 1 and later.next_cursor is None
    assert len(later.changes) == REVIEW_CHANGES_PAGE
    assert later.changes_next == 2 * REVIEW_CHANGES_PAGE
    assert {item.change.claim for item in later.changes}.isdisjoint(
        item.change.claim for item in summary.changes
    )
    (tmp_path / "summary-sizes.json").write_text(
        json.dumps(
            {"full_bytes": before_size, "summary_bytes": summary_size, "members": len(full.members)}
        )
    )


def test_line_attribution_is_exact_and_direct_submissions_have_none(tmp_path):
    from cruxible_client.contracts.get_reads import GetRequest
    from cruxible_client.contracts.procedures.line_specs import line_spec_digest
    from cruxible_core.service.discovery.get import service_playbill_get

    instance, _owner, root, line, _procedure = delivery.proposal_world(tmp_path)
    state = delivery.run_line(instance, root, line)
    assert state.status == "succeeded", state.terminal
    proposal_id = state.terminal_egress[0].proposal_id
    expected = OriginatingLine(
        identity=line.identity, artifact_digest=line_spec_digest(line).tagged
    )
    assert instance.proposal_evidence().read_admission(proposal_id).originating_line == expected
    from cruxible_client.contracts.proposal_models import ProposalAdmissionRecord
    from cruxible_core.proposals.proposal_evidence import ProposalEvidenceStore
    from cruxible_core.proposals.proposal_notes import admission_bytes

    admitted = instance.proposal_evidence().read_admission(proposal_id)
    assert admitted.tag == "playbill-proposal-admission-v2"
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="tag"):
        ProposalAdmissionRecord.model_validate(
            {**admitted.model_dump(mode="json"), "tag": "playbill-proposal-admission-v1"}
        )
    changed = admitted.model_copy(
        update={
            "originating_line": expected.model_copy(
                update={"artifact_digest": "sha256:" + "a" * 64}
            )
        }
    )
    with pytest.raises(ProposalIntegrityError, match="identity"):
        ProposalEvidenceStore.parse_model_bytes(
            admission_bytes(changed),
            ProposalAdmissionRecord,
            label="proposal admission",
            render=admission_bytes,
        )
    assert _review(instance, proposal_id).originating_line == expected
    assert _review(instance, proposal_id, detail=True).originating_line == expected
    get = service_playbill_get(instance, request=GetRequest(ref=proposal_id), access=ACCESS)
    assert get.card.originating_line == expected

    from tests.test_proposals.test_proposal_notes import _submit

    manual = _submit(instance)
    assert manual.admission.originating_line is None
    assert _review(instance, manual.admission.proposal_id).originating_line is None


def test_projection_orders_problems_then_revisions_retirements_and_pages_groups(tmp_path):
    """Mixed actions exercise the same cold builder used for admitted candidates."""
    import sqlite3

    from cruxible_core.service.proposals.summary import _SCHEMA, _build

    candidate_id = "sha256:" + "1" * 64
    members, evidence, base, proposed = [], [], {}, {}
    for i, disposition in enumerate(("create", "replace", "retire", "create")):
        path = f"subjects/test.kind/{i}.json"
        old = {"subject_kind": "test.kind", "subject_id": str(i), "status": "old"}
        new = {**old, "status": "new"}
        if disposition != "create":
            base[path] = json.dumps(old).encode()
        proposed[path] = json.dumps(new).encode()
        members.append(
            SimpleNamespace(
                path=path,
                artifact_kind="subject",
                disposition=disposition,
                closure_role="authored",
                predecessor_artifact_digest="sha256:" + "a" * 64,
                candidate_artifact_digest="sha256:" + "b" * 64,
            )
        )
        diagnostic = SimpleNamespace(model_dump=lambda **_: {"problem": "attention"})
        evidence.append(SimpleNamespace(path=path, diagnostics=(diagnostic,) if i == 3 else ()))
    instance = SimpleNamespace(
        blobs_at=lambda _, paths: {p: base[p] for p in paths if p in base},
        proposal_blobs=lambda _, paths, **__: {p: proposed[p] for p in paths},
    )
    candidate = SimpleNamespace(
        candidate_digest=candidate_id, members=members, law_evidence=evidence
    )
    with sqlite3.connect(tmp_path / "projection.sqlite3") as connection:
        connection.executescript(_SCHEMA)
        _build(connection, instance, candidate, "base", "tree", "proposal")
        groups = [
            json.loads(row[0])
            for row in connection.execute("SELECT data FROM review_groups ORDER BY priority,id")
        ]
        assert [g["disposition"] for g in groups][1:] == ["replace", "retire"] or [
            g["disposition"] for g in groups
        ][1:] == ["retire", "replace"]
        assert groups[0]["disposition"] == "create"  # problem beats disposition
        assert Counter(
            {
                key: sum(g["counts"][key] for g in groups)
                for key in ("created", "revised", "retired")
            }
        ) == {"created": 2, "revised": 1, "retired": 1}
        rows = connection.execute(
            "SELECT path FROM review_rows "
            "WHERE group_id=(SELECT id FROM review_groups WHERE priority=-1) ORDER BY problem,path"
        ).fetchall()
        assert rows[0][0].endswith("/3.json")


def test_originating_line_rejects_non_line_and_invalid_digest():
    from pydantic import ValidationError

    from cruxible_client.contracts.proposal_models import ProposalAdmissionRequest

    with pytest.raises(ValidationError):
        ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/forged",
            proposed_base_oid="a" * 40,
            originating_line={
                "identity": {"kind": "Line", "name": "forged"},
                "artifact_digest": "sha256:" + "a" * 64,
            },
        )
    with pytest.raises(ValidationError):
        OriginatingLine(
            identity=ArtifactIdentity(kind="Procedure", name="wrong"),
            artifact_digest="sha256:" + "a" * 64,
        )
    with pytest.raises(ValidationError):
        OriginatingLine(identity=ArtifactIdentity(kind="Line", name="test"), artifact_digest="bad")


def test_group_paging_template_identity_and_cursor_binding(tmp_path):
    second = delivery.item_template(
        statement={**delivery.item_template()["statement"], "qualifier": "reported"}
    )
    instance, _owner, root, line, _procedure = delivery.proposal_world(
        tmp_path, templates=(delivery.item_template(), second)
    )
    state = delivery.run_line(instance, root, line)
    assert state.status == "succeeded", state.terminal
    proposal_id = state.terminal_egress[0].proposal_id
    first = _review(instance, proposal_id, groups_limit=1)
    assert first.group_count == 2 and first.next_cursor
    second_page = _review(instance, proposal_id, groups_limit=1, summary_after=first.next_cursor)
    assert second_page.next_cursor is None
    assert {g.template for g in (*first.groups, *second_page.groups)} == {0, 1}
    assert first.groups[0].group != second_page.groups[0].group
    assert sum(g.counts.created for g in (*first.groups, *second_page.groups)) == 2
    with pytest.raises(ProposalIntegrityError, match="cursor"):
        _review(
            instance, proposal_id, summary_group=first.groups[0].group, rows_after=first.next_cursor
        )
    with pytest.raises(ProposalIntegrityError, match="cursor"):
        _review(instance, proposal_id, summary_after="bad")


def test_admitted_mixed_proposal_preserves_before_after_and_action_counts(tmp_path):
    from cruxible_client.contracts.authoring.inputs import (
        ChangeSetInput,
        ClaimRetirementInput,
        lower_authoring_input,
    )
    from cruxible_client.contracts.claims import parse_claim
    from tests.core_support._identity_support import KIND, seed_identity_surface
    from tests.support.operation_world import author
    from tests.test_service.test_subject_identity import _alias_member, submit

    instance = seed_identity_surface(tmp_path)
    created = author(
        instance,
        ChangeSetInput(
            kind="change_set",
            members=(
                _alias_member(KIND, "alpha", "Alpha before"),
                _alias_member(KIND, "beta", "Beta before"),
            ),
        ),
        name="seed-aliases",
    )
    previous = [
        parse_claim(raw, path=path) for path, raw in created.items() if path.startswith("claims/")
    ]
    previous.sort(key=lambda claim: claim.statement.subject.artifact_path)
    revised, retired = previous
    submitted = submit(
        instance,
        lower_authoring_input(
            ChangeSetInput(
                kind="change_set",
                members=(
                    _alias_member(KIND, "alpha", "New alias").model_copy(
                        update={"qualifier": "additional"}
                    ),
                    _alias_member(KIND, "alpha", "Alpha after").model_copy(
                        update={"revises": revised.identity.name}
                    ),
                    ClaimRetirementInput(
                        kind="claim_retirement", retires=retired.identity.name, reason="was-wrong"
                    ),
                ),
            )
        ),
    )
    proposal_id = submitted.status.proposal_id
    assert proposal_id, submitted.intent.last_preflight.model_dump_json(indent=2)
    full = _review(instance, proposal_id, detail=True)
    summary = _review(instance, proposal_id)
    assert summary.counts.model_dump() == {"created": 1, "revised": 1, "retired": 1}
    assert Counter(member.disposition for member in full.members) == {
        "create": 1,
        "replace": 1,
        "retire": 1,
    }
    assert [group.disposition for group in summary.groups][-1] == "create"
    revision = next(group for group in summary.groups if group.disposition == "replace")
    assert revision.shared_fields["before.object"].value == revised.statement.object.model_dump(
        mode="json"
    )
    changed = next(member for member in full.members if member.disposition == "replace")
    assert (
        revision.shared_fields["after.object"].value
        == changed.candidate_semantic_artifact["statement"]["object"]
    )
    # The same members in the write outcome's form: a revision shows before -> after,
    # a retirement the value it ends, a new Claim its value.
    from cruxible_client.contracts.claim_handles import short_claim_id

    by_claim = {item.change.claim: item.change for item in summary.changes}
    assert len(by_claim) == 3
    revised_key = short_claim_id(revised.identity.name)
    retired_key = short_claim_id(retired.identity.name)
    set_change = by_claim[revised_key]
    before_value = revised.statement.object.value
    after_value = changed.candidate_semantic_artifact["statement"]["object"]["value"]
    assert set_change.op == "set" and set_change.before == before_value
    assert set_change.after == after_value != before_value
    ended = by_claim[retired_key]
    assert ended.op == "retire" and ended.after is None
    assert ended.before == retired.statement.object.value
    (added,) = [
        change for claim, change in by_claim.items() if claim not in {revised_key, retired_key}
    ]
    assert added.op in {"set", "add"} and added.after and added.before is None
    rendered = str(summary)
    assert f"{set_change.field}: {before_value} -> {after_value}" in rendered
    assert f"retire {ended.subject} {ended.field}: {ended.before}" in rendered


@pytest.mark.parametrize(
    "options",
    [
        {"workspace_observation": {}},
        {"include_body": True},
        {"include_body": False},
        {"item_reasons_after": "cursor"},
        {"item_reasons_limit": 50},
    ],
)
def test_summary_refuses_detail_only_options_before_reading(options):
    from cruxible_client.contracts.errors import ProposalReviewOptionsInvalid

    with pytest.raises(ProposalReviewOptionsInvalid, match="--detail") as caught:
        _review(None, "unused", **options)
    assert caught.value.error_code == "cruxible.proposal.review_options_invalid"


def _project(tmp_path, artifacts, *, diagnostics=()):
    """Feed exact before/after artifacts through the production cold projection."""
    import sqlite3

    from cruxible_core.service.proposals.summary import _SCHEMA, _build

    members, evidence, base, proposed = [], [], {}, {}
    for i, (kind, old, new, role) in enumerate(artifacts):
        path = f"{kind}/{i}.json"
        members.append(
            SimpleNamespace(
                path=path,
                artifact_kind=kind,
                disposition="replace",
                closure_role=role,
                predecessor_artifact_digest="sha256:" + "a" * 64,
                candidate_artifact_digest="sha256:" + "b" * 64,
            )
        )
        base[path] = json.dumps(old).encode()
        proposed[path] = json.dumps(new).encode()
        evidence.append(SimpleNamespace(path=path, diagnostics=diagnostics))
    instance = SimpleNamespace(
        blobs_at=lambda _, paths: {p: base[p] for p in paths},
        proposal_blobs=lambda _, paths, **__: {p: proposed[p] for p in paths},
    )
    candidate = SimpleNamespace(
        candidate_digest="candidate", members=members, law_evidence=evidence
    )
    connection = sqlite3.connect(tmp_path / "projection.sqlite3")
    connection.executescript(_SCHEMA)
    _build(connection, instance, candidate, "base", "tree", "proposal")
    return connection


@pytest.mark.parametrize(
    "kind,field",
    [
        ("approval-policy", "mode"),
        ("attestation", "signer_id"),
        ("capture-contract", "selector"),
        ("changeset", "rationale"),
        ("claim-type", "value"),
        ("compiler-upgrade", "to_compiler"),
        ("contract", "shape"),
        ("document", "links"),
        ("exhaust-promotion", "promotes"),
        ("line", "procedure"),
        ("line", "parameters"),
        ("line", "bindings"),
        ("principal", "public_key"),
        ("procedure", "definition"),
        ("procedure-mandate", "scope"),
        ("procedure-runtime-policy", "result_bytes_cap"),
        ("provider", "implementation"),
        ("query-definition", "query"),
        ("resolution-contract", "clauses"),
        ("subject", "pins"),
        ("subject-kind", "key"),
        ("trigger", "condition"),
    ],
)
def test_nonclaim_changed_fields_and_digests_survive_factoring(tmp_path, kind, field):
    old = {"identity": {"kind": kind, "name": "test"}, field: {"value": "before"}}
    new = {**old, field: {"value": "after"}}
    with _project(tmp_path, [(kind, old, new, "authored")]) as connection:
        (raw,) = connection.execute("SELECT data FROM review_groups").fetchone()
        shared = json.loads(raw)["shared_fields"]
        assert shared[f"before.{field}"]["value"] == {"value": "before"}
        assert shared[f"after.{field}"]["value"] == {"value": "after"}
        assert shared["before.artifact_digest"]["value"] != shared["after.artifact_digest"]["value"]
        assert "before.identity" not in shared and "after.identity" not in shared


def test_typed_line_subject_and_definition_revisions_show_actual_fields(tmp_path):
    from cruxible_client.contracts.artifacts import ArtifactPin
    from tests.core_support._identity_support import identity_claim_type, shell

    instance, _owner, _root, line, procedure = delivery.proposal_world(tmp_path)
    subject = shell("alpha")
    pin = ArtifactPin(
        target=procedure.identity, artifact_digest="sha256:" + "1" * 64, role="producer"
    )
    definition = identity_claim_type(
        "alias", canonical_form=None, value_type={"type": "string", "max_len": 64}
    )
    artifacts = [
        ("line", line, line.model_copy(update={"parameters": {"changed": True}}), "parameters"),
        ("line", line, line.model_copy(update={"procedure": pin}), "procedure"),
        (
            "line",
            line,
            line.model_copy(
                update={
                    "bindings": {
                        key: value.model_copy(update={"operation": "changed"})
                        for key, value in line.bindings.items()
                    }
                }
            ),
            "bindings",
        ),
        ("subject", subject, subject.model_copy(update={"pins": (pin,)}), "pins"),
        (
            "claim-type",
            definition,
            definition.model_copy(
                update={"value": definition.value.model_copy(update={"max_len": 32})}
            ),
            "value",
        ),
    ]
    # The fixture's installed Line has bindings; exercise replacement of each
    # independently, using the exact typed artifacts' JSON fields.
    for i, (kind, before, after, field) in enumerate(artifacts):
        folder = tmp_path / f"case-{i}"
        folder.mkdir()
        old, new = before.model_dump(mode="json"), after.model_dump(mode="json")
        assert old[field] != new[field], field
        with _project(folder, [(kind, old, new, "authored")]) as connection:
            shared = json.loads(connection.execute("SELECT data FROM review_groups").fetchone()[0])[
                "shared_fields"
            ]
            assert shared[f"before.{field}"]["value"] == old[field]
            assert shared[f"after.{field}"]["value"] == new[field]
            definition = json.loads(
                connection.execute("SELECT data FROM review_definitions").fetchone()[0]
            )
            assert definition["action"] == "revised"
            if kind == "subject":
                assert definition["kind"] == "Subject"
                continue
            assert field in [change["field"] for change in definition["changed"]]
            if kind == "line" and field == "parameters":
                detail = definition["detail"]
                assert detail["kind"] == "line" and detail["parameters"]["changed"]["value"]
                for binding, original in zip(detail["bindings"], line.bindings.values()):
                    # A provider build shows as NAME/<12 hex>, as coordinates do.
                    name = original.build.target.name
                    head, slash, build = name.rpartition("/")
                    assert binding["provider"] == (f"{head}/{build[:12]}" if slash else name)


def test_closure_role_splits_groups_and_findings_storage_is_bounded(tmp_path):
    from cruxible_core.service.proposals.summary import MAX_ROW_FINDINGS

    old = {"identity": "subject:test", "pins": []}
    new = {**old, "pins": ["x" * 10_000]}
    diagnostic = SimpleNamespace(model_dump=lambda **_: {"message": "y" * 10_000})
    with _project(
        tmp_path,
        [
            ("subject", old, new, "authored"),
            ("subject", old, new, "generated_successor"),
            ("subject", old, new, "invalidation"),
        ],
        diagnostics=(diagnostic,) * 40,
    ) as connection:
        groups = [json.loads(r[0]) for r in connection.execute("SELECT data FROM review_groups")]
        assert {g["closure_role"] for g in groups} == {
            "authored",
            "generated_successor",
            "invalidation",
        }
        rows = [json.loads(r[0]) for r in connection.execute("SELECT data FROM review_rows")]
        assert all(
            r["finding_count"] == 40 and len(r["findings"]) == MAX_ROW_FINDINGS for r in rows
        )
        assert all(r["after"]["pins"]["truncated"] for r in rows)
        assert all(len(json.dumps(r).encode()) < 5_000 for r in rows)
        assert connection.execute("SELECT count(*) FROM review_findings").fetchone()[0] == 120


def test_proposal_wide_kinds_are_independent_of_group_page(tmp_path):
    import sqlite3

    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_core.service.proposals.summary import (
        _SCHEMA,
        MAX_SUBJECT_KINDS,
        service_review_summary,
    )

    count = MAX_SUBJECT_KINDS + 1
    digest = "sha256:" + "1" * 64
    path = tmp_path / "projection.sqlite3"
    from cruxible_core.indexes.proposal_review import initialize_review_projection

    with sqlite3.connect(path) as connection:
        initialize_review_projection(connection, _SCHEMA)
        connection.execute(
            "INSERT INTO review_builds VALUES (?,?,?,?,?)",
            (
                f"{digest};proposal",
                '{"created":21}',
                count,
                0,
                json.dumps(
                    {
                        "subject_kind_count": count,
                        "required_tier": "graph_write",
                        "activation_policy": "abort",
                        "approval_requirements": [],
                    }
                ),
            ),
        )
        for i in range(count):
            kind = f"kind.{i:02}"
            connection.execute(
                "INSERT INTO review_kinds VALUES (?,?,?)",
                (f"{digest};proposal", kind, '{"created":1}'),
            )
            connection.execute(
                "INSERT INTO review_groups VALUES (?,?,?,?)",
                (
                    f"{digest};proposal",
                    kind,
                    1,
                    json.dumps(
                        {
                            "subject_kind": kind,
                            "artifact_kind": "subject",
                            "disposition": "create",
                            "closure_role": "authored",
                            "counts": {"created": 1},
                            "shared_fields": {},
                            "varying_columns": [],
                        }
                    ),
                ),
            )
    coordinate = AcceptedCoordinate(
        git_oid="a" * 40,
        semantic_root="sha256:" + "a" * 64,
        generation_root="sha256:" + "b" * 64,
        compiler_digest="sha256:" + "c" * 64,
    )
    evidence = SimpleNamespace(
        read_admission=lambda _: SimpleNamespace(
            proposal_id="proposal", originating_line=None, rationale=None
        ),
        read_evaluation=lambda _: SimpleNamespace(
            candidate_digest=digest, evaluated_tree_oid="tree", evaluated_base_oid="base"
        ),
    )
    instance = SimpleNamespace(
        proposal_evidence=lambda: evidence,
        proposal_review_projection_path=lambda: path,
        refusal_index=lambda: SimpleNamespace(rejection_reason_counts=lambda *args, **kwargs: {}),
        coordinate_for_oid=lambda _: SimpleNamespace(
            git_oid=coordinate.git_oid,
            semantic_root=coordinate.semantic_root,
            generation_root=coordinate.generation_root,
            compiler=SimpleNamespace(rule_digest=coordinate.compiler_digest),
        ),
    )
    first = service_review_summary(instance, proposal_id="proposal", groups_limit=1)
    second = service_review_summary(
        instance, proposal_id="proposal", groups_limit=1, after=first.next_cursor
    )
    assert len(first.groups) == 1 and first.groups[0].subject_kind != second.groups[0].subject_kind
    assert first.subject_kinds == second.subject_kinds
    assert len(first.subject_kinds) == MAX_SUBJECT_KINDS
    assert first.subject_kind_count == count and first.subject_kinds_truncated


def test_summary_preserves_governance_and_bounded_item_reasons(tmp_path):
    instance, _owner, root, line, _procedure = delivery.proposal_world(tmp_path)
    state = delivery.run_line(instance, root, line)
    proposal = state.terminal_egress[0].proposal_id
    summary = _review(instance, proposal)
    full = _review(instance, proposal, detail=True)
    assert summary.required_tier == full.governance["required_tier"]
    assert [r.model_dump(mode="json") for r in summary.approval_requirements] == full.governance[
        "approval_requirements"
    ]
    assert summary.item_reason_count == full.item_reason_count == 1
    assert summary.item_reasons[0].value["reason"] == full.item_reasons[0].reason
    rendered = str(summary)
    assert "Required tier:" in rendered and "Item reasons: 1" in rendered
    assert "--detail" in rendered
    # The reviewer's view: each Claim in the write outcome's form, with the item's
    # own reason and the text it cites, read from the Capture body.
    (claim,) = [item for item in summary.changes if item.change.claim is not None]
    assert claim.rationale == full.item_reasons[0].reason
    assert claim.change.verdict is not None
    assert claim.citations and claim.citations[0].capture.startswith("CAP-")
    assert claim.citations[0].text and not claim.citations[0].text_withheld
    assert f"because: {claim.rationale}" in rendered
    assert f"| {claim.citations[0].text.splitlines()[0]}" in rendered
    # A reader without body read sees where the citation points, not its text.
    blind = _review(instance, proposal, access=BodyAccessContext(principal_id="blind"))
    (cited,) = [item for item in blind.changes if item.change.claim is not None]
    assert cited.citations[0].text is None and cited.citations[0].text_withheld


def test_summary_prior_refusals_are_bounded_and_ordered_as_problems(tmp_path):
    from tests.test_proposals import test_prior_refusal_receipts as refusals

    instance, _ = refusals.seed_claims(tmp_path)
    first = refusals._propose(
        instance, "wi-44", "ready", body=b"status: ready (44)", rationale="First read."
    )
    refusals._reject(instance, first, "the feed was stale that day")
    again = refusals._cite(
        instance,
        "wi-44",
        "ready",
        capture_digest=first.capture_digest,
        rationale="Read again.",
        with_subject=True,
    )
    summary = _review(instance, refusals._proposal_id(again))
    assert summary.prior_refusal_member_count == 1
    assert summary.groups[0].artifact_kind == "claim"
    row = summary.groups[0].rows[0]
    assert row.path == again.claim_path
    assert len(row.prior_refusals) == 1 and not row.prior_refusals_more
    receipt = row.prior_refusals[0].value
    assert receipt["rationale"] == "the feed was stale that day"
    assert receipt["proposal_id"] == refusals._proposal_id(first)


def test_projection_format_invalidation_and_candidate_pruning(tmp_path):
    import sqlite3

    from cruxible_core.indexes.proposal_review import (
        REVIEW_PROJECTION_VERSION,
        initialize_review_projection,
        prune_review_projection,
    )
    from cruxible_core.service.proposals.summary import _SCHEMA

    path = tmp_path / "projection.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.executescript(_SCHEMA)
        connection.execute("INSERT INTO review_builds VALUES ('old','{}',0,0,'{}')")
        connection.commit()
        initialize_review_projection(connection, _SCHEMA)
        assert connection.execute("PRAGMA user_version").fetchone()[0] == REVIEW_PROJECTION_VERSION
        assert connection.execute("SELECT count(*) FROM review_builds").fetchone()[0] == 0
        connection.executemany(
            "INSERT INTO review_builds VALUES (?,'{}',0,0,'{}')", [("retired",), ("keep",)]
        )
        connection.executemany(
            "INSERT INTO review_rows VALUES (?,'group',1,'path','{}')", [("retired",), ("keep",)]
        )
    prune_review_projection(path, "retired")
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT candidate FROM review_builds").fetchall() == [("keep",)]
        assert connection.execute("SELECT candidate FROM review_rows").fetchall() == [("keep",)]


def test_a_format_5_note_summary_with_no_cited_captures_is_discarded(tmp_path):
    """Round-two F-002: an intermediate build wrote format-5 note summaries that hold
    the section's file and heading with an empty cited-Capture list; a cache hit
    would serve them unredacted. Format 6 discards every earlier build (format 7,
    which adds a Provider's detail, discards format 6 the same way)."""

    import sqlite3

    from cruxible_core.indexes.proposal_review import (
        REVIEW_PROJECTION_VERSION,
        initialize_review_projection,
    )
    from cruxible_core.service.proposals.summary import _SCHEMA

    assert REVIEW_PROJECTION_VERSION >= 6
    path = tmp_path / "projection.sqlite3"
    note = {
        "kind": "Note",
        "name": "NOTE-" + "1" * 32,
        "action": "created",
        "detail": {"kind": "note", "file": "repo.notes", "section": ["Reason"], "about": []},
    }
    with sqlite3.connect(path) as connection:
        connection.executescript(_SCHEMA)
        connection.execute("PRAGMA user_version=5")
        connection.execute(
            "INSERT INTO review_builds VALUES ('cand','{}',0,0,?)",
            (json.dumps({"cited_captures": []}),),
        )
        connection.execute(
            "INSERT INTO review_definitions VALUES ('cand',0,?)", (json.dumps(note),)
        )
        connection.commit()
        initialize_review_projection(connection, _SCHEMA)
        assert connection.execute("PRAGMA user_version").fetchone()[0] == REVIEW_PROJECTION_VERSION
        for table in ("review_builds", "review_definitions"):
            assert connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


@pytest.mark.parametrize("close", ["accept", "reject"])
def test_closing_a_proposal_prunes_its_summary(tmp_path, close):
    import sqlite3

    instance, owner, root, line, _ = delivery.proposal_world(tmp_path)
    state = delivery.run_line(instance, root, line)
    proposal = state.terminal_egress[0].proposal_id
    summary = _review(instance, proposal)
    with sqlite3.connect(instance.proposal_review_projection_path()) as connection:
        assert (
            connection.execute(
                "SELECT count(*) FROM review_builds WHERE candidate=?",
                (f"{summary.candidate_digest};{proposal}",),
            ).fetchone()[0]
            == 1
        )
    if close == "accept":
        from tests.core_support._retirement_support import activate_proposal

        activate_proposal(instance, owner, proposal)
    else:
        from cruxible_core.service.proposals.proposals import service_reject_playbill_proposal

        service_reject_playbill_proposal(
            instance,
            proposal_id=proposal,
            actor_id="reviewer",
            reason="reviewed",
            rejected_at="2026-11-02T12:00:00.000000Z",
        )
    with sqlite3.connect(instance.proposal_review_projection_path()) as connection:
        assert connection.execute("SELECT count(*) FROM review_builds").fetchone()[0] == 0
    if close == "accept":
        # A historical read may rebuild the disposable cache after retirement.
        # The next cold sweep must prune it even without a candidate file.
        _review(instance, proposal)
        instance.retire_settled_candidates()
        with sqlite3.connect(instance.proposal_review_projection_path()) as connection:
            assert connection.execute("SELECT count(*) FROM review_builds").fetchone()[0] == 0


@pytest.mark.parametrize("kind,heading", [("capability", "Capability"), ("contract", "Contract")])
def test_a_versioned_definition_reads_as_its_name_and_version(tmp_path, kind, heading):
    """A Capability or Contract carries name and version, not an identity: the review
    showed `capability v1` for each of the base kit's eight."""

    old = {"name": "web.fetch", "version": 1, "description": "before"}
    new = {**old, "description": "after"}
    with _project(tmp_path, [(kind, old, new, "authored")]) as connection:
        definition = json.loads(
            connection.execute("SELECT data FROM review_definitions").fetchone()[0]
        )
    assert (definition["kind"], definition["name"]) == (heading, "web.fetch/v1")


def test_withholding_covers_definition_fields_on_every_surface():
    """C14 (review P1): a Runbook description can copy a restricted Capture's text, so a
    withheld summary drops each definition's fields and keeps kind, name and action."""

    from cruxible_client.contracts.text_display import render_review_summary
    from cruxible_core.service.proposals.summary import withhold_summary_values

    secret = "private note copied from the restricted capture"
    summary = ProposalReviewSummary.model_validate(
        {
            "proposal_id": "sha256:" + "a" * 64,
            "candidate_digest": "sha256:" + "b" * 64,
            "settlement_base": {
                "git_oid": "0" * 40,
                "semantic_root": "sha256:" + "1" * 64,
                "generation_root": "sha256:" + "2" * 64,
                "compiler_digest": "sha256:" + "3" * 64,
            },
            "counts": {"created": 1, "revised": 1},
            "subject_kinds": {},
            "subject_kind_count": 0,
            "required_tier": "governed_write",
            "activation_policy": "snapshot",
            "approval_requirements": [],
            "findings": [],
            "finding_count": 0,
            "groups": [],
            "group_count": 0,
            "definitions": [
                {
                    "kind": "Runbook",
                    "name": "acme.daily",
                    "action": "created",
                    "detail": {"kind": "runbook", "description": secret, "steps": ["Line:a"]},
                },
                {
                    "kind": "Trigger",
                    "name": "acme.nightly",
                    "action": "revised",
                    "changed": [
                        {"field": "note", "before": {"value": "old"}, "after": {"value": secret}}
                    ],
                },
            ],
            "definition_count": 2,
        }
    )
    reader = BodyAccessContext(principal_id="reader", can_read_body=True)
    # A build that records no cited Captures withholds (fail closed): the same branch
    # a restricted citation takes, without needing an instance.
    withheld = withhold_summary_values(None, summary, None, reader)
    assert withheld.withheld is not None
    assert [(d.kind, d.name, d.action) for d in withheld.definitions] == [
        ("Runbook", "acme.daily", "created"),
        ("Trigger", "acme.nightly", "revised"),
    ]
    assert all(d.detail is None and d.changed == () for d in withheld.definitions)
    text = render_review_summary(withheld)
    for served in (withheld.model_dump_json(), str(withheld), text):
        assert secret not in served
    assert "  Runbook acme.daily: created" in text
    assert "definition fields" in text
    # A reader with the key still sees them.
    keyed = BodyAccessContext(principal_id="key", can_read_body=True, can_read_restricted=True)
    assert secret in str(withhold_summary_values(None, summary, None, keyed))


def test_an_erased_citation_says_erased_not_just_no_excerpt(tmp_path):
    """Review P2: after an authorized erasure of the cited Capture, the review showed the
    citation's handle and source with no text and no sign the evidence was destroyed."""

    from unittest.mock import patch

    from tests.test_service.test_capture_erasure import BECAUSE, _erase

    original = claims.file_contract
    with patch.object(claims, "file_contract", lambda **kw: original(erasure=True, **kw)):
        instance, workspace = claims.claims_world(
            tmp_path, {"entries": [{"id": "item-1", "status": "open"}]}
        )
    claims.install(instance, claims.claims_spec())
    state = claims.run(instance, workspace)
    proposal_id = state.terminal_egress[0].proposal_id
    before = _review(instance, proposal_id, groups=False)
    (cited,) = [c for change in before.changes for c in change.citations]
    assert cited.text and cited.erased is None and not cited.unavailable

    world = SimpleNamespace(instance=instance, capture=cited.capture)
    preview = _erase(world)
    assert _erase(world, dry_run=False, at=preview.coordinate.digest).status == "erased"

    after = _review(instance, proposal_id, groups=False)
    (gone,) = [c for change in after.changes for c in change.citations]
    assert gone.text is None and not gone.unavailable
    assert gone.erased is not None and gone.erased.because == BECAUSE
    lines = str(after).splitlines()
    assert any(line.startswith("      erased by ") and BECAUSE in line for line in lines)


def test_a_missing_cited_body_reads_as_unavailable(tmp_path, monkeypatch):
    """A body missing or damaged (not erased) reads as unavailable, by the landing index."""

    instance, _owner, root, line, _procedure = delivery.proposal_world(tmp_path)
    state = delivery.run_line(instance, root, line)
    proposal_id = state.terminal_egress[0].proposal_id
    from cruxible_core.storage import read_positions

    monkeypatch.setattr(read_positions, "body_present", lambda *_a, **_k: False)
    summary = _review(instance, proposal_id, groups=False)
    citations = [c for change in summary.changes for c in change.citations]
    assert citations and all(c.unavailable and c.text is None for c in citations)
    assert "unavailable: the cited body is missing or damaged here" in str(summary)


@pytest.mark.parametrize("present", [True, False])
def test_a_citation_without_excerpt_ranges_still_reads_unavailable(tmp_path, monkeypatch, present):
    """Review r2 P2: with no span mappings the citation returned before its availability
    check, so a missing body looked like an ordinary citation. Presence comes from the
    landing index, independently of excerpt ranges, and no body is read."""

    import sqlite3

    from cruxible_core.service.proposals import review_view
    from cruxible_core.storage import read_positions

    instance, _owner, root, line, _procedure = delivery.proposal_world(tmp_path)
    state = delivery.run_line(instance, root, line)
    _review(instance, state.terminal_egress[0].proposal_id, groups=False)
    with sqlite3.connect(instance.proposal_review_projection_path()) as connection:
        rows = [
            json.loads(data) for (data,) in connection.execute("SELECT data FROM review_changes")
        ]
    row = next(item for item in rows if item["citations"])
    # An admitted Claim with no byte-span mappings: its citations map no excerpt.
    row = {**row, "spans": []}
    original = read_positions.body_present
    monkeypatch.setattr(
        read_positions,
        "body_present",
        lambda store, digest: original(store, digest) and present,
    )
    reads: list[str] = []
    monkeypatch.setattr(review_view.CitedText, "_body", lambda self, digest: reads.append(digest))
    cited = review_view.CitedText(instance, ACCESS, withheld=False)
    change = review_view.review_change(row, cited=cited, reason=lambda _path: None, withheld=False)
    (citation,) = change.citations[:1]
    assert citation.text is None and citation.erased is None
    assert citation.unavailable is (not present)
    assert ("unavailable" in citation.model_dump_json()) is (not present)
    from cruxible_client.contracts.text_display import review_change_lines

    text = "\n".join(review_change_lines(change))
    assert ("unavailable: the cited body is missing or damaged here" in text) is (not present)
    assert reads == []


def test_a_new_field_a_guidance_link_and_a_note_review_as_what_they_say():
    """coldcli-17, coldps-06, psw F15, sec N8: their review read only `created`; it now
    shows the field's type, roles and evidence, the page's links, and the note's
    section and Subjects."""

    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.doc_sections import section_digest
    from cruxible_client.contracts.documents import DocumentLink, DocumentShell
    from cruxible_client.contracts.notes import Note, note_identity
    from cruxible_client.contracts.proposal_summary import ReviewDefinition
    from cruxible_client.contracts.text_display import review_definition_lines
    from cruxible_core.service.proposals.review_view import definition_row
    from tests.core_support._identity_support import KIND, identity_claim_type

    field = identity_claim_type("alias", canonical_form=None, value_type={"type": "string"})
    page = DocumentShell(
        identity="document:doc-review-guide",
        document_kind="guidance",
        title="How to review aliases",
        media_type="text/markdown",
        body_digest="sha256:" + "4" * 64,
        links=(DocumentLink(relation="guides", target_identity=f"ClaimType:{KIND}.alias"),),
        governance_scope=("guidance",),
        lifecycle={"revision": 1},
    )
    note = Note(
        identity=note_identity("notes", ("Triage", "Why")),
        source_id="notes",
        section=("Triage", "Why"),
        capture_digest="sha256:" + "1" * 64,
        section_digest=section_digest(b"x"),
        about=(ArtifactIdentity(kind="Subject", name=f"{KIND}/wi-1"),),
    )

    def lines(kind: str, artifact: object, disposition: str = "create") -> list[str]:
        dumped = artifact.model_dump(mode="json")  # type: ignore[attr-defined]
        _key, row = definition_row(
            path=f"{kind}/x.json",
            artifact_kind=kind,
            disposition=disposition,
            old=None if disposition == "create" else dumped,
            new=dumped,
            before=None,
            after=None,
        )
        return review_definition_lines(
            ReviewDefinition.model_validate(row), file_paths={"notes": "docs/notes.md"}
        )

    shown = lines("claim-type", field)
    assert shown[0] == f"  ClaimType {KIND}.alias: created"
    rows = {line.split()[0]: line.split(None, 1)[1] for line in shown[1:]}
    assert rows["value"] == "string{max_len: 256}" and rows["cardinality"] == "one"
    assert rows["kinds"] == KIND and rows["roles"] == "observation"
    assert "admits" in rows and "playbill." not in "\n".join(shown)
    # A revised field lists its changed fields instead of restating the whole type.
    assert lines("claim-type", field, "replace") == [f"  ClaimType {KIND}.alias: revised"]

    shown = lines("document", page)
    assert shown[0] == "  Document doc-review-guide: created"
    assert any(line.split() == ["guides", f"ClaimType:{KIND}.alias"] for line in shown)
    assert any("How to review aliases" in line for line in shown)

    shown = lines("note", note)
    assert shown[0] == f"  Note {note.identity.name}: created"
    assert any(line.split() == ["section", "docs/notes.md#Triage/Why"] for line in shown)
    assert any(line.split() == ["about", f"{KIND}/wi-1"] for line in shown)


def test_a_provider_build_reviews_as_its_package_operations_and_reach():
    """Cold run A3: a provider-install review listed no operations, so the reviewer
    read raw JSON to see what code, capabilities and endpoints they approved. The
    build now shows its package, build key, control domain and each operation."""

    from cruxible_client.contracts.proposal_summary import (
        ReviewDefinition,
        ReviewProviderDefinition,
    )
    from cruxible_client.contracts.providers import provider_path
    from cruxible_client.contracts.text_display import review_definition_lines
    from cruxible_core.service.proposals.review_view import definition_row
    from tests.support.operation_world import operation, operation_build

    truncating = operation("listing", effect="external_read").model_copy(
        update={"may_truncate": True}
    )
    build = operation_build(
        operations=(operation("compute"), truncating),
        endpoints=("api.example.com",),
        extras=("net",),
    )
    dumped = build.model_dump(mode="json")
    retired = {**dumped, "lifecycle": {**dumped["lifecycle"], "state": "retired"}}

    def row(disposition: str, old: object, new: object) -> ReviewDefinition:
        _key, stored = definition_row(
            path=provider_path(build.identity.name),
            artifact_kind="provider",
            disposition=disposition,
            old=old,  # type: ignore[arg-type]
            new=new,  # type: ignore[arg-type]
            before=None,
            after=None,
        )
        return ReviewDefinition.model_validate(stored)

    created = row("create", None, dumped)
    assert created.kind == "Provider" and created.action == "created"
    detail = created.detail
    assert isinstance(detail, ReviewProviderDefinition)
    assert (detail.provider, detail.build, detail.control_domain) == (
        "demo-provider",
        build.build_key,
        "demo-provider",
    )
    assert (detail.package, detail.version, detail.materialization) == (
        "demo-provider",
        "1.0.0",
        "local",
    )
    by_name = {item.name: item for item in detail.operations}
    assert set(by_name) == {"compute", "listing"}
    assert by_name["compute"].effect == "pure" and not by_name["compute"].may_truncate
    assert by_name["listing"].effect == "external_read" and by_name["listing"].may_truncate
    assert by_name["compute"].in_ == by_name["compute"].out == "test.value@1"
    assert by_name["compute"].declared_endpoints == ("api.example.com",)
    assert by_name["compute"].requires_extras == ("net",)
    # The wire spells the Contract refs ``in`` and ``out``, as the build does.
    wire = created.model_dump(mode="json")["detail"]["operations"][0]
    assert wire["in"] == "test.value@1" and "in_" not in wire
    assert "may_truncate" not in wire

    text = review_definition_lines(created)
    short = build.build_key[:12]  # type: ignore[index]
    assert text[0] == f"  Provider demo-provider/{short}: created"
    rows = {line.split()[0]: line.split(None, 1)[1] for line in text[1:5]}
    assert rows == {
        "package": "demo-provider 1.0.0 (local)",
        "build": build.build_key,
        "control": "demo-provider",
        "op": "compute: pure  test.value@1 -> test.value@1",
    }
    assert "    op listing: external_read  test.value@1 -> test.value@1  may truncate" in text
    assert any(line.split() == ["endpoints", "api.example.com"] for line in text)
    assert any(line.split() == ["extras", "net"] for line in text)
    assert not any(line.lstrip().startswith(("{", "[")) for line in text)

    # A retirement still names the build and what it served: that is what is withdrawn.
    gone = row("retire", dumped, retired)
    assert gone.action == "retired" and isinstance(gone.detail, ReviewProviderDefinition)
    assert review_definition_lines(gone)[0] == f"  Provider demo-provider/{short}: retired"
