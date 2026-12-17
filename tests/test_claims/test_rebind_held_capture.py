"""B2 (core-070-rebind-held-capture-and-accumulate-alert) tests.

Verifies:
1. ``rebind A -> B`` on a Claim holding ``A + B`` (via ``--file``, ``--capture``,
   ``--from-capture``, and located own words): advances generation, drops ``A``,
   keeps only ``B``, preserves the predecessor chain, and clears ``citation_drifted``
   in ``next``.
2. Identical-content re-observation and recitation stay no-ops when not rebinding.
3. Claim law security/provenance invariants: wrong-contract, wrong-role,
   wrong-origin, located-own-words mismatch, unmatched drop, and compiler rev 74
   (``claim_rebind_held=False``) all refuse with ``cruxible.claim.rebind_unmatched``.
4. Same-value ``set`` keeps accumulating (never wipes multi-source citations) and
   surfaces ``CitationsRetainedWarning`` (``cruxible.write.citations_retained``)
   naming retained citations and an accurate, runnable ``rebind`` pointer without
   falsely calling un-observed citations drifted.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from cruxible_client import contracts as api
from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage
from cruxible_client.authoring.write_evidence import observe_evidence
from cruxible_client.contracts.artifacts import ArtifactLifecycle
from cruxible_client.contracts.captures import (
    parse_capture_envelope,
)
from cruxible_client.contracts.claim_handles import CLAIM_FULL_RE
from cruxible_client.contracts.claim_types import (
    claim_type_digest,
    claim_type_path,
    parse_claim_type,
    render_claim_type,
)
from cruxible_client.contracts.claims import (
    ClaimBacking,
    ClaimCitation,
    claim_artifact_digest,
    claim_path,
    parse_claim,
    render_claim,
)
from cruxible_client.contracts.get_reads import GetRequest
from cruxible_client.contracts.text_display import render_write_outcome, write_outcome_lines
from cruxible_client.contracts.write import (
    CitationsRetainedWarning,
    FileEvidence,
    SectionEvidence,
    WriteOutcome,
    WriteRequest,
    capture_handle,
)
from cruxible_core.coverage.adapter import WorkingSourceObservation
from cruxible_core.coverage.contracts import CoverageAccessProfile, CoverageCardBudget
from cruxible_core.coverage.indexes import CoverageScanBudget
from cruxible_core.indexes.projection import AcceptedCoordinate
from cruxible_core.proposals.proposals import ProposalAdmissionRequest
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
from cruxible_core.service.authoring.write_verbs import service_playbill_write
from cruxible_core.service.change_preview import compact_coordinate
from cruxible_core.service.claims.claim_refs import resolve_claim_ref
from cruxible_core.service.discovery.coverage import service_resolve_playbill_coverage
from cruxible_core.service.discovery.get import service_playbill_get
from cruxible_core.service.discovery.next import (
    NextRequest,
    NextWorkspaceObservation,
    service_playbill_next,
)
from cruxible_core.storage.cas import BodyAccessContext
from tests.core_support._write_support import (
    KIND,
    OWNER,
    caller,
    report_evidence,
    seed_write_surface,
)
from tests.test_claims.test_claim_located_own_words import LocatedWorld, located
from tests.test_claims.test_claim_type_v7_revisions import v7_type

WI1 = f"{KIND}/wi-1"
WI2 = f"{KIND}/wi-2"
_ACCESS = BodyAccessContext(principal_id="reader", can_read_body=True)

_TWO_FILES_CATALOG = """\
tag: playbill-source-catalog-v1
catalog_kind: portable
entries:
  - name: repo.reports
    locator: reports.md
    document_id: reports
    document_kind: note
    title: Reports
    media_type: text/markdown
    compiler_profile: document-v1
    required_tier: governed_write
    governance_scope: [Document:reports]
  - name: repo.notes
    locator: notes.md
    document_id: notes
    document_kind: note
    title: Notes
    media_type: text/markdown
    compiler_profile: document-v1
    required_tier: governed_write
    governance_scope: [Document:notes]
"""

_NEXT_PROFILE = {
    "tag": "playbill-coverage-access-profile-v1",
    "profile_id": "b2-next",
    "permitted_access_classes": ["instance", "public"],
    "disclose_restricted_existence": True,
}


@pytest.fixture
def instance(tmp_path: Path) -> PlaybillInstance:
    inst, _ = seed_write_surface(tmp_path)
    return inst


def _write(
    instance: PlaybillInstance,
    *changes: dict[str, Any],
    because: str = "Confirmed.",
    surface: str = "cli",
    dry_run: bool = False,
    accept: str = "if_allowed",
    full_ids: bool = False,
    sources: tuple[dict[str, Any], ...] = (),
) -> WriteOutcome:
    payload: dict[str, Any] = {
        "because": because,
        "changes": list(changes),
        "surface": surface,
        "dry_run": dry_run,
        "accept": accept,
        "full_ids": full_ids,
    }
    if sources:
        payload["sources"] = list(sources)
    return service_playbill_write(
        instance,
        request=WriteRequest.model_validate(payload),
        caller=caller(),
    )


def _set(subject: str, field: str, value: Any, **extra: Any) -> dict[str, Any]:
    return {"op": "set", "subject": subject, "field": field, "value": value, **extra}


def _full_claim_id(instance: PlaybillInstance, claim: str) -> str:
    coord = instance.accepted_coordinate()
    bare = claim.removeprefix("Claim:")
    if CLAIM_FULL_RE.fullmatch(bare):
        return bare
    return resolve_claim_ref(instance, coord, claim, require_live=False).claim_id


def _claim(instance: PlaybillInstance, claim: str) -> Any:
    coord = instance.accepted_coordinate()
    full = _full_claim_id(instance, claim)
    path = claim_path(full)
    content = instance.blob_at(coord.git_oid, path)
    assert content is not None
    return parse_claim(content, path=path)


def _generation(instance: PlaybillInstance) -> int:
    return compact_coordinate(instance, instance.accepted_coordinate()).generation


def _claim_citations(instance: PlaybillInstance, claim: str) -> tuple[ClaimCitation, ...]:
    from cruxible_core.service.evidence.attachments import claim_with_active_attachments

    coord = instance.accepted_coordinate()
    return tuple(
        claim_with_active_attachments(instance, coord, _claim(instance, claim)).backing.citations
    )


def _setup_two_files(workspace: Path, *, reports_text: str, notes_text: str) -> None:
    (workspace / ".cruxible").mkdir(parents=True, exist_ok=True)
    (workspace / ".cruxible" / "files.yaml").write_text(_TWO_FILES_CATALOG, encoding="utf-8")
    (workspace / "reports.md").write_text(reports_text, encoding="utf-8")
    (workspace / "notes.md").write_text(notes_text, encoding="utf-8")


def _file_ev(workspace: Path, spec: str) -> dict[str, Any]:
    observed = observe_evidence(FileEvidence.parse(spec), workspace=workspace)
    assert observed is not None
    return observed.model_dump(mode="json")


def _section_ev(
    workspace: Path, file: str, section: tuple[str, ...], *, own_words: bool = True
) -> dict[str, Any]:
    observed = observe_evidence(
        SectionEvidence(file=file, section=section, own_words=own_words),
        workspace=workspace,
    )
    assert observed is not None
    return observed.model_dump(mode="json")


def _set_revision_evidence(instance: PlaybillInstance, field: str, revision_evidence: str) -> None:
    path = claim_type_path(f"{KIND}.{field}")
    head = instance.accepted_coordinate()
    raw = instance.blob_at(head.git_oid, path)
    assert raw is not None
    current = parse_claim_type(raw, path=path)
    updated = current.model_copy(
        update={
            "revision_evidence": revision_evidence,
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_type_digest(current).tagged),
        }
    )
    tree = dict(instance.tree_at(head.git_oid))
    tree[path] = render_claim_type(updated)
    result = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref=f"refs/proposals/owner/rev-ev-{field}-{revision_evidence}",
            proposed_base_oid=head.git_oid,
        ),
        candidate_tree=tree,
        timestamp="2026-12-03T12:00:00.000000Z",
    )
    assert result.candidate is not None, result.evaluation
    service_activate_playbill_proposal(
        instance, proposal_id=result.admission.proposal_id, activated_by=OWNER.actor_id
    )


class _CoverageClient:
    def __init__(self, instance: PlaybillInstance) -> None:
        self.instance = instance

    def resolve_coverage(self, instance_id: str, **values: Any) -> api.CoverageResult:
        result = service_resolve_playbill_coverage(
            self.instance,
            instance_id=instance_id,
            observations=tuple(
                WorkingSourceObservation.model_validate(item) for item in values["observations"]
            ),
            at=(
                None
                if values["at"] is None
                else AcceptedCoordinate.model_validate(values["at"].model_dump())
            ),
            budget=CoverageCardBudget.model_validate(values["budget"]),
            scan_budget=CoverageScanBudget.model_validate(values["scan_budget"]),
        )
        return api.CoverageResult(
            coordinate=api.AcceptedCoordinate.model_validate(result.at.model_dump()),
            result=result.model_dump(mode="json"),
        )


def _next_drifted(instance: PlaybillInstance, workspace: Path) -> list[Any]:
    coordinate = api.AcceptedCoordinate.model_validate(
        AcceptedCoordinate.from_internal(instance.accepted_coordinate()).model_dump()
    )
    observed, pinned = observe_next_workspace_with_coverage(
        _CoverageClient(instance),
        instance.descriptor.instance_id,
        workspace,
        coordinate=coordinate,
        access_profile=_NEXT_PROFILE,
    )
    page = service_playbill_next(
        instance,
        request=NextRequest(
            at=AcceptedCoordinate.model_validate(pinned.model_dump()),
            evaluation_time=datetime(2026, 12, 3, 12, tzinfo=UTC),
            access_profile=CoverageAccessProfile.model_validate(_NEXT_PROFILE),
            workspace_observation=NextWorkspaceObservation.model_validate(observed),
        ),
    )
    return [item for item in page.items if item.reason == "citation_drifted"]


# -- 1. rebind A -> B on A + B lands cleanly and clears drift in next ----------------


def test_rebind_held_file_citation_lands_revision_drops_old_and_clears_next_drift(
    instance: PlaybillInstance, tmp_path: Path
) -> None:
    """mk4 Track 1 S03/S05: A drifts, same-value set adds B, rebind A -> B clears drift."""

    workspace = tmp_path / "ws"
    first = _write(
        instance,
        _set(WI1, "measured", 5, evidence=report_evidence(workspace, "measured five v1")),
        because="Initial measurement.",
    )
    assert first.status == "accepted", first
    claim = first.changes[0].claim
    assert claim is not None
    (cit_a,) = _claim_citations(instance, claim)
    cit_a_short = cit_a.citation_id.partition(":")[2][:12]

    # Edit reports.md so citation A drifts.
    (workspace / "reports.md").write_text("# Reports\n\nmeasured five v2\n", encoding="utf-8")
    drifted_before = _next_drifted(instance, workspace)
    assert len(drifted_before) == 1
    assert drifted_before[0].repair.arguments["citation"] == cit_a_short

    # Same-value set accumulates B alongside drifted A and emits CitationsRetainedWarning.
    accum = _write(
        instance,
        _set(WI1, "measured", 5, evidence=_file_ev(workspace, "reports.md#measured five v2")),
        because="Re-observed after file edit.",
    )
    assert accum.status == "accepted", accum
    citations_ab = _claim_citations(instance, claim)
    assert len(citations_ab) == 2
    cit_b = next(item for item in citations_ab if item.citation_id != cit_a.citation_id)

    (warn,) = accum.warnings
    assert isinstance(warn, CitationsRetainedWarning)
    assert warn.code == "cruxible.write.citations_retained"
    assert warn.claim == claim
    assert warn.retained_citations == (cit_a_short,)
    assert "drifted" not in warn.message.lower()
    assert f"--citation {cit_a_short}" in warn.repair
    assert "--file 'reports.md#measured five v2'" in warn.repair

    # A is still drifted in next while held alongside B.
    assert len(_next_drifted(instance, workspace)) == 1

    gen_before = _generation(instance)
    prev_digest = claim_artifact_digest(_claim(instance, claim)).tagged

    # Rebind A -> B via --file (reobserved path in lowering + held replacement in Claim law).
    rebound = _write(
        instance,
        {
            "op": "rebind",
            "target": claim,
            "citation": cit_a_short,
            "evidence": _file_ev(workspace, "reports.md#measured five v2"),
        },
        because="Drop drifted citation A onto already-held B.",
    )
    assert rebound.status == "accepted", rebound.model_dump(mode="json")
    assert rebound.coordinate.generation == gen_before + 1
    assert rebound.warnings == ()

    after_claim = _claim(instance, claim)
    assert after_claim.lifecycle.predecessor_digest == prev_digest
    assert tuple(after_claim.backing.citations) == (cit_b,)
    assert after_claim.backing.capture_digests == (cit_b.capture_digest,)

    # Drift in next is completely cleared!
    assert _next_drifted(instance, workspace) == []

    # History shows stated -> reobserved -> rebound.
    history = service_playbill_get(
        instance,
        request=GetRequest(ref=claim, detail="history"),
        access=_ACCESS,
    ).history
    assert history is not None
    assert [item.change for item in history.revisions][:3] == ["rebound", "reobserved", "stated"]


def test_rebind_held_capture_by_capture_handle_and_from_capture_lands_a_plus_b_to_b(
    instance: PlaybillInstance, tmp_path: Path
) -> None:
    """Both --capture B and --from-capture A --capture B cleanly drop A and keep B."""

    workspace = tmp_path / "ws"
    first = _write(
        instance,
        _set(WI1, "measured", 5, evidence=report_evidence(workspace, "reading alpha")),
    )
    claim1 = first.changes[0].claim
    assert claim1 is not None
    (cit_a1,) = _claim_citations(instance, claim1)
    cap_a = cit_a1.capture_digest

    # Second Claim also cites cap_a so we can test --from-capture too.
    second_claim = (
        _write(
            instance,
            _set(
                WI2, "measured", 7, evidence={"kind": "capture", "capture": capture_handle(cap_a)}
            ),
        )
        .changes[0]
        .claim
    )
    assert second_claim is not None

    # Same-value set adds B on claim1, then same-value set adds B on claim2.
    (workspace / "reports.md").write_text("# Reports\n\nreading beta\n", encoding="utf-8")
    _write(
        instance,
        _set(WI1, "measured", 5, evidence=_file_ev(workspace, "reports.md#reading beta")),
    )
    citations_1 = _claim_citations(instance, claim1)
    cit_b1 = next(item for item in citations_1 if item.capture_digest != cap_a)
    cap_b = cit_b1.capture_digest

    _write(
        instance,
        _set(WI2, "measured", 7, evidence={"kind": "capture", "capture": capture_handle(cap_b)}),
    )
    assert len(_claim_citations(instance, second_claim)) == 2

    # 1. Rebind claim1 via explicit --citation A --capture B (recited path in lowering).
    gen1 = _generation(instance)
    prev1 = claim_artifact_digest(_claim(instance, claim1)).tagged
    res1 = _write(
        instance,
        {
            "op": "rebind",
            "target": claim1,
            "citation": cit_a1.citation_id.partition(":")[2][:12],
            "evidence": {"kind": "capture", "capture": capture_handle(cap_b)},
        },
        because="Move claim1 from A onto already-held B.",
    )
    assert res1.status == "accepted", res1
    assert res1.coordinate.generation == gen1 + 1
    assert _claim(instance, claim1).lifecycle.predecessor_digest == prev1
    assert _claim_citations(instance, claim1) == (cit_b1,)

    # 2. Rebind claim2 via --from-capture A --capture B.
    gen2 = _generation(instance)
    res2 = _write(
        instance,
        {
            "op": "rebind",
            "from_capture": capture_handle(cap_a),
            "evidence": {"kind": "capture", "capture": capture_handle(cap_b)},
        },
        because="Move remaining claims off A onto already-held B.",
    )
    assert res2.status == "accepted", res2
    assert res2.coordinate.generation == gen2 + 1
    (only_cit_2,) = _claim_citations(instance, second_claim)
    assert only_cit_2.capture_digest == cap_b


def test_rebind_held_located_own_words_on_same_file_lands_cleanly(
    instance: PlaybillInstance, tmp_path: Path
) -> None:
    """Located own words A + B in the same file cleanly rebinds A -> B."""

    workspace = tmp_path / "ws"
    report_evidence(workspace, "bootstrap")
    (workspace / "reports.md").write_text("# Reports\n\n## Review\n\nReady v1.\n", encoding="utf-8")
    first = _write(
        instance,
        _set(
            WI1,
            "status",
            "ready",
            evidence=_section_ev(workspace, "reports.md", ("Reports", "Review")),
        ),
    )
    claim = first.changes[0].claim
    assert claim is not None
    (cit_a,) = _claim_citations(instance, claim)

    (workspace / "reports.md").write_text("# Reports\n\n## Review\n\nReady v2.\n", encoding="utf-8")
    accum = _write(
        instance,
        _set(
            WI1,
            "status",
            "ready",
            evidence=_section_ev(workspace, "reports.md", ("Reports", "Review")),
        ),
    )
    assert accum.status == "accepted"
    citations_ab = _claim_citations(instance, claim)
    assert len(citations_ab) == 2
    cit_b = next(item for item in citations_ab if item.citation_id != cit_a.citation_id)

    gen_before = _generation(instance)
    rebound = _write(
        instance,
        {
            "op": "rebind",
            "target": claim,
            "citation": cit_a.citation_id.partition(":")[2][:12],
            "evidence": _section_ev(workspace, "reports.md", ("Reports", "Review")),
        },
        because="Drop older located own words onto current section.",
    )
    assert rebound.status == "accepted", rebound.model_dump(mode="json")
    assert rebound.coordinate.generation == gen_before + 1
    assert _claim_citations(instance, claim) == (cit_b,)


# -- 2. Non-rebind identical-content re-observation stays a no-op -------------------


def test_identical_content_reobservation_and_recitation_stay_noops_when_not_rebinding(
    instance: PlaybillInstance, tmp_path: Path
) -> None:
    workspace = tmp_path / "ws"
    ev = report_evidence(workspace, "measured five")
    first = _write(instance, _set(WI1, "measured", 5, evidence=ev))
    assert first.status == "accepted"
    claim = first.changes[0].claim
    assert claim is not None
    (cit_a,) = _claim_citations(instance, claim)
    gen = _generation(instance)

    # Repeat same-value set with identical file text -> no-op, no generation bump, no warning.
    reobs = _write(instance, _set(WI1, "measured", 5, evidence=ev))
    assert reobs.status in {"accepted", "unchanged"}
    assert reobs.coordinate.generation == gen
    assert reobs.changes[0].already_live is True
    assert reobs.warnings == ()
    assert _claim_citations(instance, claim) == (cit_a,)

    # Repeat same-value set citing exact existing Capture -> no-op, no generation bump, no warning.
    recite = _write(
        instance,
        _set(
            WI1,
            "measured",
            5,
            evidence={"kind": "capture", "capture": capture_handle(cit_a.capture_digest)},
        ),
    )
    assert recite.status in {"accepted", "unchanged"}
    assert recite.coordinate.generation == gen
    assert recite.changes[0].already_live is True
    assert recite.warnings == ()

    # Rebind replacing A with exact same Capture A stays a no-op (nothing dropped).
    self_rebind = _write(
        instance,
        {
            "op": "rebind",
            "target": claim,
            "citation": cit_a.citation_id.partition(":")[2][:12],
            "evidence": {"kind": "capture", "capture": capture_handle(cit_a.capture_digest)},
        },
    )
    assert self_rebind.status == "accepted"
    assert self_rebind.coordinate.generation == gen
    assert _claim_citations(instance, claim) == (cit_a,)


# -- 3. Strict Claim law security and provenance invariants -------------------------


def _propose_candidate_claim(
    instance: PlaybillInstance,
    claim_id: str,
    *,
    keep_citations: tuple[ClaimCitation, ...],
    name: str,
) -> list[str]:
    """Hand-author a same-statement candidate keeping only ``keep_citations``."""

    from cruxible_client.contracts.claim_evidence_attachments import (
        claim_evidence_digest,
        render_claim_evidence,
    )
    from cruxible_core.service.evidence.attachments import (
        active_claim_evidence_attachments,
        claim_with_active_attachments,
    )

    head = instance.accepted_coordinate()
    full = _full_claim_id(instance, claim_id)
    path = claim_path(full)
    raw = instance.blob_at(head.git_oid, path)
    assert raw is not None
    prev = parse_claim(raw, path=path)
    active_atts = active_claim_evidence_attachments(instance, head, prev.identity.qualified)
    merged = claim_with_active_attachments(instance, head, prev)
    store = instance.body_store()
    kept_captures = tuple(sorted({item.capture_digest for item in keep_citations}))
    kept_envelopes = [
        parse_capture_envelope(store.read(digest, access=_ACCESS)) for digest in kept_captures
    ]
    kept_commitments = {env.commitment.digest for env in kept_envelopes}
    kept_contracts = {env.capture_contract_digest for env in kept_envelopes}
    candidate = prev.model_copy(
        update={
            "backing": ClaimBacking(
                procedure_evidence=merged.backing.procedure_evidence,
                referent_context=merged.backing.referent_context,
                capture_digests=kept_captures,
                citations=tuple(
                    sorted(keep_citations, key=lambda item: item.citation_id.encode("ascii"))
                ),
                input_claim_digests=merged.backing.input_claim_digests,
                reducer_digest=merged.backing.reducer_digest,
                source_mappings=tuple(
                    mapping
                    for mapping in merged.backing.source_mappings
                    if any(span.content_digest in kept_commitments for span in mapping.spans)
                ),
            ),
            "pins": tuple(
                pin
                for pin in merged.pins
                if pin.role != "capture-contract" or pin.artifact_digest in kept_contracts
            ),
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_artifact_digest(prev).tagged),
        }
    )
    tree = dict(instance.tree_at(head.git_oid))
    tree[path] = render_claim(candidate)
    for att_path, att_obj in active_atts:
        retired_att = att_obj.model_copy(
            update={
                "lifecycle": ArtifactLifecycle(
                    state="retired",
                    predecessor_digest=claim_evidence_digest(att_obj).tagged,
                )
            }
        )
        tree[att_path] = render_claim_evidence(retired_att)
    result = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref=f"refs/proposals/owner/{name}",
            proposed_base_oid=head.git_oid,
        ),
        candidate_tree=tree,
        timestamp="2026-12-03T12:30:00.000000Z",
    )
    return [diag.code for diag in result.evaluation.diagnostics]


def test_wrong_contract_and_wrong_origin_held_drops_still_refuse(
    instance: PlaybillInstance, tmp_path: Path
) -> None:
    """Wrong contract, wrong origin, and cross-contract rebind beside a sibling all refuse."""

    workspace = tmp_path / "ws"
    _setup_two_files(
        workspace,
        reports_text="# Reports\n\nreports v1\nreports v2\n",
        notes_text="# Notes\n\nnotes v1\nnotes v2\n",
    )
    first = _write(
        instance,
        _set(WI1, "measured", 5, evidence=_file_ev(workspace, "reports.md#reports v1")),
    )
    claim = first.changes[0].claim
    assert claim is not None
    (cit_r1,) = _claim_citations(instance, claim)

    # Accumulate notes v1 (different contract!) alongside reports v1.
    _write(
        instance,
        _set(WI1, "measured", 5, evidence=_file_ev(workspace, "notes.md#notes v1")),
    )
    cit_n1 = next(
        item for item in _claim_citations(instance, claim) if item.citation_id != cit_r1.citation_id
    )

    # Hand-authored drop of reports v1 keeping only notes v1 -> REFUSED (wrong contract).
    assert "cruxible.claim.rebind_unmatched" in _propose_candidate_claim(
        instance, claim, keep_citations=(cit_n1,), name="drop-wrong-contract"
    )

    # Now accumulate reports v2 (matching sibling) so Claim holds [r1, n1, r2].
    _write(
        instance,
        _set(WI1, "measured", 5, evidence=_file_ev(workspace, "reports.md#reports v2")),
    )
    assert len(_claim_citations(instance, claim)) == 3

    # Trying to rebind r1 onto ALREADY-HELD n1 (wrong contract) refuses even though r2 is held!
    wrong_held = _write(
        instance,
        {
            "op": "rebind",
            "target": claim,
            "citation": cit_r1.citation_id.partition(":")[2][:12],
            "evidence": {"kind": "capture", "capture": capture_handle(cit_n1.capture_digest)},
        },
    )
    assert wrong_held.refusal is not None
    assert wrong_held.refusal.code == "cruxible.claim.rebind_unmatched"

    # Trying to rebind r1 onto NEW notes v2 (wrong contract) ALSO refuses even though r2 is held!
    wrong_new = _write(
        instance,
        {
            "op": "rebind",
            "target": claim,
            "citation": cit_r1.citation_id.partition(":")[2][:12],
            "evidence": _file_ev(workspace, "notes.md#notes v2"),
        },
    )
    assert wrong_new.refusal is not None
    assert wrong_new.refusal.code == "cruxible.claim.rebind_unmatched"

    # Accumulate own words (wrong origin/role) and try dropping reports/notes keeping only self.
    _write(instance, _set(WI1, "measured", 5), because="Self words only.")
    cit_self = next(
        item for item in _claim_citations(instance, claim) if item.origin == "self_source"
    )
    assert "cruxible.claim.rebind_unmatched" in _propose_candidate_claim(
        instance, claim, keep_citations=(cit_self,), name="drop-to-self"
    )


def test_wrong_role_located_mismatch_and_unmatched_drop_refuse(tmp_path: Path) -> None:
    """Wrong role, located-own-words file/unlocated mismatch, and unmatched drop refuse."""

    located_dir = tmp_path / "located"
    located_dir.mkdir()
    world = LocatedWorld(located_dir)
    world.seed(v7_type())

    # 1. Wrong role: evidence + copy under the same file contract -> dropping evidence refuses.
    tree, path = world.author(located(b"status: ev\n"), citation_role="evidence")
    world.accept(tree, name="ev")
    claim_id = parse_claim(tree[path], path=path).identity.name
    (cit_ev,) = world.claim(claim_id).backing.citations  # type: ignore[union-attr]
    tree, _ = world.author(located(b"status: cp\n"), citation_role="copy", claim_ref=claim_id)
    world.accept(tree, name="cp")
    cit_cp = next(
        item
        for item in world.claim(claim_id).backing.citations  # type: ignore[union-attr]
        if item.citation_id != cit_ev.citation_id
    )
    assert (cit_ev.role, cit_cp.role) == ("evidence", "copy")
    assert "cruxible.claim.rebind_unmatched" in _propose_candidate_claim(
        world.instance, claim_id, keep_citations=(cit_cp,), name="drop-wrong-role"
    )

    # 2. Located own words in repo.reports + repo.elsewhere -> dropping reports refuses.
    located_dir_2 = tmp_path / "located-2"
    located_dir_2.mkdir()
    world2 = LocatedWorld(located_dir_2)
    world2.seed(v7_type())
    tree2, path2 = world2.author_located(located(b"status: ready a\n", source="repo.reports"))
    world2.accept(tree2, name="loc-a")
    loc_claim = parse_claim(tree2[path2], path=path2).identity.name
    (cit_loc_a,) = world2.claim(loc_claim).backing.citations  # type: ignore[union-attr]
    tree2, _ = world2.author_located(
        located(b"status: ready b\n", source="repo.elsewhere"), claim_ref=loc_claim
    )
    world2.accept(tree2, name="loc-b")
    cit_loc_b = next(
        item
        for item in world2.claim(loc_claim).backing.citations  # type: ignore[union-attr]
        if item.citation_id != cit_loc_a.citation_id
    )
    assert "cruxible.claim.rebind_unmatched" in _propose_candidate_claim(
        world2.instance, loc_claim, keep_citations=(cit_loc_b,), name="drop-located-wrong-file"
    )

    # 3. Located own words in repo.reports + unlocated own words -> dropping located refuses.
    unlocated_payload = world2.payload(
        located(b"status: unlocated\n"), claim_ref=loc_claim
    ).model_copy(update={"located_at": None})
    tree3, _ = world2.lower(unlocated_payload)
    world2.accept(tree3, name="unloc")
    cit_unloc = next(
        item
        for item in world2.claim(loc_claim).backing.citations  # type: ignore[union-attr]
        if item.citation_id not in {cit_loc_a.citation_id, cit_loc_b.citation_id}
    )
    assert "cruxible.claim.rebind_unmatched" in _propose_candidate_claim(
        world2.instance,
        loc_claim,
        keep_citations=(cit_loc_b, cit_unloc),
        name="drop-located-for-unlocated",
    )

    # 4. Unmatched drop (keeping no citations) refuses.
    assert "cruxible.claim.rebind_unmatched" in _propose_candidate_claim(
        world.instance, claim_id, keep_citations=(), name="drop-all"
    )


def test_claim_law_rev74_gate_still_refuses_held_only_rebind(
    instance: PlaybillInstance, tmp_path: Path
) -> None:
    """With claim_rebind_held=False (compiler rev <= 75), A + B -> B keeps frozen refusal."""

    from cruxible_client.contracts.claims import AcceptedClaim, evaluate_claim_law
    from cruxible_client.contracts.laws import CLAIM_LAW

    workspace = tmp_path / "ws"
    first = _write(
        instance, _set(WI1, "measured", 5, evidence=report_evidence(workspace, "reading one"))
    )
    claim_id = first.changes[0].claim
    assert claim_id is not None
    (cit_a,) = _claim_citations(instance, claim_id)
    (workspace / "reports.md").write_text("# Reports\n\nreading two\n", encoding="utf-8")
    _write(
        instance,
        _set(WI1, "measured", 5, evidence=_file_ev(workspace, "reports.md#reading two")),
    )
    from cruxible_core.service.evidence.attachments import claim_with_active_attachments

    prev = claim_with_active_attachments(
        instance, instance.accepted_coordinate(), _claim(instance, claim_id)
    )
    cit_b = next(item for item in prev.backing.citations if item.citation_id != cit_a.citation_id)

    store = instance.body_store()
    env_b = parse_capture_envelope(store.read(cit_b.capture_digest, access=_ACCESS))
    candidate = prev.model_copy(
        update={
            "backing": ClaimBacking(
                procedure_evidence=prev.backing.procedure_evidence,
                referent_context=prev.backing.referent_context,
                capture_digests=(cit_b.capture_digest,),
                citations=(cit_b,),
                input_claim_digests=prev.backing.input_claim_digests,
                reducer_digest=prev.backing.reducer_digest,
                source_mappings=tuple(
                    m
                    for m in prev.backing.source_mappings
                    if any(s.content_digest == env_b.commitment.digest for s in m.spans)
                ),
            ),
            "pins": tuple(
                pin
                for pin in prev.pins
                if pin.role != "capture-contract"
                or pin.artifact_digest == env_b.capture_contract_digest
            ),
            "lifecycle": ArtifactLifecycle(predecessor_digest=claim_artifact_digest(prev).tagged),
        }
    )

    head = instance.accepted_coordinate()
    full = _full_claim_id(instance, claim_id)
    path = claim_path(full)
    tree = instance.tree_at(head.git_oid)
    from cruxible_client.contracts.captures import (
        AcceptedCaptureContract,
        capture_contract_digest,
        parse_capture_contract,
    )
    from cruxible_client.contracts.claim_types import AcceptedClaimType
    from cruxible_client.contracts.claims import claim_statement_digest
    from cruxible_client.contracts.subjects import AcceptedSubject, parse_subject, subject_digest

    ct_path = claim_type_path(prev.statement.predicate)
    ct = parse_claim_type(tree[ct_path], path=ct_path)
    subj_path = prev.statement.subject.artifact_path
    subj = parse_subject(tree[subj_path], path=subj_path)
    contracts = {}
    for member_path, content in tree.items():
        if member_path.startswith("capture-contracts/"):
            parsed_cc = parse_capture_contract(content, path=member_path)
            contracts[parsed_cc.identity.qualified] = AcceptedCaptureContract(
                path=member_path,
                contract=parsed_cc,
                artifact_digest=capture_contract_digest(parsed_cc).tagged,
            )

    kwargs: dict[str, Any] = {
        "path": path,
        "principals": instance.accepted_principal_registry(head),
        "predecessor": AcceptedClaim(
            path=path,
            claim=prev,
            statement_digest=claim_statement_digest(prev.statement).tagged,
            artifact_digest=claim_artifact_digest(prev).tagged,
        ),
        "subjects": {
            subj_path: AcceptedSubject(
                path=subj_path, shell=subj, artifact_digest=subject_digest(subj).tagged
            )
        },
        "claim_types": {
            ct.identity.qualified: AcceptedClaimType(
                path=ct_path, claim_type=ct, artifact_digest=claim_type_digest(ct).tagged
            )
        },
        "capture_contracts": contracts,
        "capture_store": store,
        "law_digest": CLAIM_LAW.digest,
        "claim_type_v7_semantics": True,
        "historical_capture_contract": lambda digest: instance.accepted_capture_contract_version(
            AcceptedCoordinate.from_internal(head), digest
        ),
        "claim_rebind": True,
    }
    rev74 = evaluate_claim_law(candidate, claim_rebind_held=False, **kwargs)
    assert rev74.verdict == "refused"
    assert [d.code for d in rev74.diagnostics] == ["cruxible.claim.rebind_unmatched"]

    rev76 = evaluate_claim_law(candidate, claim_rebind_held=True, **kwargs)
    assert rev76.verdict == "accepted", rev76.diagnostics


# -- 4. Same-value set accumulation notice across surfaces and policies --------------


@pytest.mark.parametrize("revision_evidence", ["replace", "accumulate"])
@pytest.mark.parametrize("surface", ["cli", "sdk", "mcp"])
def test_same_value_set_accumulates_and_emits_clear_notice_on_all_surfaces(
    instance: PlaybillInstance, tmp_path: Path, revision_evidence: str, surface: str
) -> None:
    _set_revision_evidence(instance, "measured", revision_evidence)
    workspace = tmp_path / "ws"
    first = _write(
        instance,
        _set(WI1, "measured", 5, evidence=report_evidence(workspace, "count: 5")),
        surface=surface,
    )
    assert first.status == "accepted" and first.warnings == ()
    claim = first.changes[0].claim
    assert claim is not None
    (cit_a,) = _claim_citations(instance, claim)
    cit_a_short = cit_a.citation_id.partition(":")[2][:12]

    # Different-value set under replace drops old citations and emits NO retained warning.
    if revision_evidence == "replace":
        changed_val = _write(
            instance,
            _set(WI1, "measured", 6, evidence=report_evidence(workspace, "count: 6")),
            surface=surface,
        )
        assert changed_val.status == "accepted" and changed_val.warnings == ()
        (cit_a,) = _claim_citations(instance, claim)
        cit_a_short = cit_a.citation_id.partition(":")[2][:12]
        current_value = 6
    else:
        current_value = 5

    (workspace / "reports.md").write_text("# Reports\n\ncount: updated\n", encoding="utf-8")
    ev_b = _file_ev(workspace, "reports.md#count: updated")

    # Dry-run also surfaces the notice before landing!
    preview = _write(
        instance,
        _set(WI1, "measured", current_value, evidence=ev_b),
        surface=surface,
        dry_run=True,
    )
    assert preview.status == "would_accept"
    (preview_warn,) = preview.warnings
    assert isinstance(preview_warn, CitationsRetainedWarning)
    assert preview_warn.retained_citations == (cit_a_short,)

    # Real write accumulates A + B and emits CitationsRetainedWarning.
    outcome = _write(
        instance,
        _set(WI1, "measured", current_value, evidence=ev_b),
        surface=surface,
    )
    assert outcome.status == "accepted"
    assert len(_claim_citations(instance, claim)) == 2
    (warn,) = outcome.warnings
    assert isinstance(warn, CitationsRetainedWarning)
    assert warn.code == "cruxible.write.citations_retained"
    assert warn.change == 0
    assert warn.claim == claim
    assert warn.retained_citations == (cit_a_short,)
    assert "drifted" not in warn.message.lower()
    assert cit_a_short in warn.message
    assert warn.repair in warn.message
    if surface == "cli":
        assert warn.repair.startswith(f"cruxible rebind {claim} --citation {cit_a_short} --file ")
    elif surface == "sdk":
        assert warn.repair.startswith(f'cx.rebind("{claim}", citation="{cit_a_short}", file=')
    else:
        assert '"op": "rebind"' in warn.repair and cit_a_short in warn.repair

    # Rendered text prints the warning line to stderr.
    lines = write_outcome_lines(outcome)
    warning_lines = [
        (text, err) for text, err in lines if "cruxible.write.citations_retained" in text
    ]
    assert len(warning_lines) == 1
    assert warning_lines[0][1] is True
    assert cit_a_short in render_write_outcome(outcome)


def test_multi_source_same_value_set_keeps_both_sources_and_avoids_cross_contract_rebind(
    instance: PlaybillInstance, tmp_path: Path
) -> None:
    """Accumulating a second file keeps both and never suggests a cross-contract rebind."""

    workspace = tmp_path / "ws"
    _setup_two_files(
        workspace,
        reports_text="# Reports\n\nreports finding\n",
        notes_text="# Notes\n\nnotes corroboration\n",
    )
    first = _write(
        instance,
        _set(WI1, "measured", 5, evidence=_file_ev(workspace, "reports.md#reports finding")),
    )
    claim = first.changes[0].claim
    assert claim is not None
    (cit_reports,) = _claim_citations(instance, claim)
    cit_reports_short = cit_reports.citation_id.partition(":")[2][:12]

    second = _write(
        instance,
        _set(WI1, "measured", 5, evidence=_file_ev(workspace, "notes.md#notes corroboration")),
        surface="cli",
    )
    assert second.status == "accepted"
    assert len(_claim_citations(instance, claim)) == 2
    (warn,) = [w for w in second.warnings if isinstance(w, CitationsRetainedWarning)]
    assert warn.retained_citations == (cit_reports_short,)
    assert "drifted" not in warn.message.lower()
    # Must NOT suggest replacing reports.md citation with notes.md!
    assert "notes.md" not in warn.repair
    assert "--file '<FILE#ANCHOR>'" in warn.repair


def test_citations_retained_warning_respects_full_ids_and_awaiting_approval(
    instance: PlaybillInstance, tmp_path: Path
) -> None:
    workspace = tmp_path / "ws"
    first = _write(
        instance,
        _set(WI1, "measured", 5, evidence=report_evidence(workspace, "val a")),
        full_ids=True,
    )
    full_claim = first.changes[0].claim
    assert full_claim is not None and CLAIM_FULL_RE.fullmatch(full_claim)
    (workspace / "reports.md").write_text("# Reports\n\nval b\n", encoding="utf-8")
    ev_b = _file_ev(workspace, "reports.md#val b")

    # awaiting_approval (accept="never") with full_ids=True keeps 32-hex ID.
    pending = _write(
        instance,
        _set(WI1, "measured", 5, evidence=ev_b),
        accept="never",
        full_ids=True,
    )
    assert pending.status == "awaiting_approval"
    (pending_warn,) = pending.warnings
    assert isinstance(pending_warn, CitationsRetainedWarning)
    assert pending_warn.claim == full_claim
    assert full_claim in pending_warn.message and full_claim in pending_warn.repair

    # Default full_ids=False shortens to 12-hex handle.
    accepted = _write(instance, _set(WI1, "measured", 5, evidence=ev_b))
    assert accepted.status == "accepted"
    (short_warn,) = accepted.warnings
    assert isinstance(short_warn, CitationsRetainedWarning)
    assert len(short_warn.claim) == len("CLM-") + 12
    assert full_claim not in short_warn.message and full_claim not in short_warn.repair


def test_whole_snapshot_replacement_marks_only_proven_drifted_citation(
    instance: PlaybillInstance, tmp_path: Path
) -> None:
    """Whole-snapshot replacement establishes drift on the old digest without scanning workspace."""

    from cruxible_client.contracts.authoring.models import (
        SnapshotSelectionObservation,
        SnapshotSelectionSelector,
    )
    from cruxible_client.contracts.sources import SnapshotSourceSpec

    v1 = b"snapshot version one\n"
    v2 = b"snapshot version two\n"
    d1 = "sha256:" + hashlib.sha256(v1).hexdigest()
    d2 = "sha256:" + hashlib.sha256(v2).hexdigest()
    instance.body_store().store(v1)
    instance.body_store().store(v2)

    src_v1 = {
        "source_id": "snap.report",
        "spec": SnapshotSourceSpec(body_digest=d1, byte_length=len(v1)).model_dump(mode="json"),
    }
    obs_v1 = SnapshotSelectionObservation(
        source_id="snap.report",
        source_content_digest=d1,
        source_byte_length=len(v1),
        selector=SnapshotSelectionSelector(mode="whole"),
        selected_bytes_digest=d1,
    )
    first = _write(
        instance,
        _set(
            WI1,
            "status",
            "ready",
            evidence={
                "kind": "snapshot",
                "source_id": "snap.report",
                "whole": True,
                "observation": obs_v1.model_dump(mode="json"),
            },
        ),
        sources=(src_v1,),
    )
    assert first.status == "accepted", first
    claim = first.changes[0].claim
    assert claim is not None
    (cit_v1,) = _claim_citations(instance, claim)
    cit_v1_short = cit_v1.citation_id.partition(":")[2][:12]

    src_v2 = {
        "source_id": "snap.report",
        "spec": SnapshotSourceSpec(body_digest=d2, byte_length=len(v2)).model_dump(mode="json"),
        "replace": True,
    }
    obs_v2 = SnapshotSelectionObservation(
        source_id="snap.report",
        source_content_digest=d2,
        source_byte_length=len(v2),
        selector=SnapshotSelectionSelector(mode="whole"),
        selected_bytes_digest=d2,
    )
    second = _write(
        instance,
        _set(
            WI1,
            "status",
            "ready",
            evidence={
                "kind": "snapshot",
                "source_id": "snap.report",
                "whole": True,
                "replace": True,
                "observation": obs_v2.model_dump(mode="json"),
            },
        ),
        sources=(src_v2,),
    )
    assert second.status == "accepted", second
    (warn,) = [w for w in second.warnings if isinstance(w, CitationsRetainedWarning)]
    assert warn.retained_citations == (cit_v1_short,)
    assert f"{cit_v1_short} (drifted)" in warn.message
    assert "--capture CAP-" in warn.repair

    # Rebinding onto the already-held v2 snapshot capture drops v1 cleanly!
    citations = _claim_citations(instance, claim)
    cit_v2 = next(item for item in citations if item.citation_id != cit_v1.citation_id)
    rebound = _write(
        instance,
        {
            "op": "rebind",
            "target": claim,
            "citation": cit_v1_short,
            "evidence": {"kind": "capture", "capture": capture_handle(cit_v2.capture_digest)},
        },
        because="Move onto replaced snapshot v2.",
    )
    assert rebound.status == "accepted", rebound.model_dump(mode="json")
    assert _claim_citations(instance, claim) == (cit_v2,)


def test_rebind_new_located_own_words_across_files_preserves_rev76_replay_compatibility(
    tmp_path: Path,
) -> None:
    """Adding a new located own-words replacement across files still passes rev-76 replay."""

    world = LocatedWorld(tmp_path)
    world.seed(v7_type())
    tree1, path1 = world.author_located(located(b"status: ready a\n", source="repo.reports"))
    world.accept(tree1, name="loc-a")
    claim_id = parse_claim(tree1[path1], path=path1).identity.name
    (cit_a,) = world.claim(claim_id).backing.citations  # type: ignore[union-attr]

    # Re-binding by adding a brand-new located own-words citation in another file keeps
    # the pre-existing revision-76 replacement rule (non-empty `added` is not tightened).
    rebound_payload = world.payload(
        located(b"status: ready b\n", source="repo.elsewhere"),
        claim_ref=claim_id,
    ).model_copy(update={"replaces_citations": (cit_a.citation_id,)})
    tree2, _ = world.lower(rebound_payload)
    world.accept(tree2, name="rebind-cross-file-new")
    (cit_b,) = world.claim(claim_id).backing.citations  # type: ignore[union-attr]
    assert cit_b.citation_id != cit_a.citation_id


def test_rebind_to_second_occurrence_of_identical_text_does_not_reuse_first_occurrence(
    instance: PlaybillInstance, tmp_path: Path
) -> None:
    """Rebinding to a second occurrence of identical bytes in a file creates its own citation."""

    import base64

    from cruxible_client.contracts.authoring.models import (
        WorkingAnchorWindow,
        WorkingDigestCoordinate,
        WorkingSelectionObservation,
    )

    workspace = tmp_path / "ws"
    report_evidence(workspace, "initial reading")
    first = _write(
        instance,
        _set(WI1, "measured", 5, evidence=_file_ev(workspace, "reports.md#initial reading")),
    )
    claim_id = first.changes[0].claim
    assert claim_id is not None
    (cit_old,) = _claim_citations(instance, claim_id)

    body = b"status: ready\n---\nstatus: ready\n"
    (workspace / "reports.md").write_bytes(body)
    whole_digest = "sha256:" + hashlib.sha256(body).hexdigest()
    selected = b"status: ready\n"
    selected_digest = "sha256:" + hashlib.sha256(selected).hexdigest()
    selected_b64 = base64.b64encode(selected).decode("ascii")
    coord = WorkingDigestCoordinate(
        source_content_digest=whole_digest,
        source_byte_length=len(body),
    )

    def _obs(start: int, occurrence: int) -> dict[str, Any]:
        obs = WorkingSelectionObservation(
            source_id="repo.reports",
            coordinate=coord,
            selected_content_base64=selected_b64,
            selected_bytes_digest=selected_digest,
            selector=WorkingAnchorWindow(
                anchor="status: ready",
                start_byte=start,
                end_byte=start + len(selected),
                observed_occurrence_count=2,
                selected_occurrence=occurrence,
            ),
        )
        return {
            "kind": "file",
            "file": "reports.md#status: ready",
            "observation": obs.model_dump(mode="json"),
        }

    # Accumulate occurrence 1 alongside cit_old.
    accum = _write(instance, _set(WI1, "measured", 5, evidence=_obs(0, 1)))
    assert accum.status == "accepted", accum.model_dump(mode="json")
    citations = _claim_citations(instance, claim_id)
    assert len(citations) == 2
    cit_occ1 = next(item for item in citations if item.citation_id != cit_old.citation_id)

    # Rebind cit_old onto occurrence 2 (identical bytes, different byte range & occurrence):
    # must NOT silently reuse occurrence 1!
    rebound = _write(
        instance,
        {
            "op": "rebind",
            "target": claim_id,
            "citation": cit_old.citation_id.partition(":")[2][:12],
            "evidence": _obs(body.rindex(selected), 2),
        },
        because="Rebind older citation onto second occurrence.",
    )
    assert rebound.status == "accepted", rebound.model_dump(mode="json")
    final_citations = _claim_citations(instance, claim_id)
    assert len(final_citations) == 2
    assert cit_old.citation_id not in {item.citation_id for item in final_citations}
    assert cit_occ1.citation_id in {item.citation_id for item in final_citations}
    cit_occ2 = next(item for item in final_citations if item.citation_id != cit_occ1.citation_id)
    env_occ2 = parse_capture_envelope(
        instance.body_store().read(cit_occ2.capture_digest, access=_ACCESS)
    )
    assert env_occ2.source.selector["working_selection"]["selected_occurrence"] == 2
    assert env_occ2.source.selector["working_selection"]["start_byte"] == body.rindex(selected)


def test_rebind_replaces_uses_authoritative_historical_lookup_without_scanning_capture_contracts(
    instance: PlaybillInstance, tmp_path: Path
) -> None:
    """_rebind_replaces resolves contracts via O(1) authoritative lookup, never .values()."""

    from collections.abc import Iterator, Mapping

    from cruxible_client.contracts.claims import _rebind_replaces
    from cruxible_client.contracts.projection import AcceptedCoordinate as PublicCoordinate
    from cruxible_core.proposals.proposals import historical_capture_contract_resolver

    class _ForbidValuesMapping(Mapping[str, Any]):
        def __getitem__(self, key: str) -> Any:
            raise AssertionError(f"unexpected direct lookup {key}")

        def __iter__(self) -> Iterator[str]:
            raise AssertionError("capture_contracts catalog scan is forbidden on indexed path")

        def __len__(self) -> int:
            raise AssertionError("capture_contracts len is forbidden on indexed path")

    workspace = tmp_path / "ws"
    first = _write(
        instance, _set(WI1, "measured", 5, evidence=report_evidence(workspace, "reading one"))
    )
    claim_id = first.changes[0].claim
    assert claim_id is not None
    (cit_a,) = _claim_citations(instance, claim_id)
    (workspace / "reports.md").write_text("# Reports\n\nreading two\n", encoding="utf-8")
    _write(
        instance,
        _set(WI1, "measured", 5, evidence=_file_ev(workspace, "reports.md#reading two")),
    )
    from cruxible_core.service.evidence.attachments import claim_with_active_attachments

    prev = claim_with_active_attachments(
        instance, instance.accepted_coordinate(), _claim(instance, claim_id)
    )
    cit_b = next(item for item in prev.backing.citations if item.citation_id != cit_a.citation_id)

    coord = PublicCoordinate.from_internal(instance.accepted_coordinate())
    resolver = historical_capture_contract_resolver(
        instance.accepted_artifact_version,
        coord,
        indexed=True,
    )
    assert _rebind_replaces(
        (cit_a,),
        (cit_b,),
        (cit_a, cit_b),
        store=instance.body_store(),
        capture_contracts=_ForbidValuesMapping(),
        historical_capture_contract=resolver,
        claim_id=claim_id,
        allow_held=True,
    )
    # Even a missing/unknown contract digest must short-circuit without calling .values().
    missing_resolver = historical_capture_contract_resolver(
        lambda *_args, **_kwargs: None,
        coord,
        indexed=True,
    )
    assert not _rebind_replaces(
        (cit_a,),
        (cit_b,),
        (cit_a, cit_b),
        store=instance.body_store(),
        capture_contracts=_ForbidValuesMapping(),
        historical_capture_contract=missing_resolver,
        claim_id=claim_id,
        allow_held=True,
    )
