"""End-to-end tests for Core 0.8 W4A-1 Part B: ``sdk-resolved-authoring-output``.

Covers complete resolved ClaimType and SubjectKind definitions with machine-readable
per-value origin attribution (``explicit``, ``defaulted``, ``inferred``, ``inherited``)
across all three required surfaces:

1. Dry-run transaction plans (``with cx.tx(..., dry_run=True) as preview:``)
2. Proposal reviews (``cx.proposal(pid).review()``) with policy/authority deltas
3. Accepted transaction receipts pinned to ``tx.receipt.accepted_coordinate``,
   verified byte-for-byte against independent readback at ``cx.at(coord)``.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi.testclient import TestClient

import cruxible_client
from cruxible_client import (
    CLEAR,
    ClaimPolicy,
    Cruxible,
    Field,
    PolicyAuthorityDelta,
    Ref,
    ResolvedAuthoringDefinition,
    ResolvedAuthoringMap,
    ResolvedClaimType,
    ResolvedReviewedProposal,
    ResolvedSubjectKind,
    Subject,
)
from cruxible_client.authoring.approval import ReviewedProposal
from cruxible_client.authoring.signing import LocalEd25519ApprovalSigner
from cruxible_client.contracts.authoring.inputs import (
    CaptureContractInput,
    CaptureContractInputRecord,
)
from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.claim_types import ClaimType, claim_type_digest
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.subject_kinds import SubjectKind, subject_kind_digest
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.governance.keys import public_key_hex_from_private_file
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from tests.test_server.conftest import playbill_http  # noqa: F401


class Maintainer(Subject):
    """Repository maintainer responsible for security reviews."""

    handle: Annotated[str, Field(key=True)]
    team: str


class Advisory(Subject):
    """Upstream security advisory under triage."""

    severity: Literal["low", "medium", "high", "critical"]
    summary: str


class Waiver(Subject):
    """Time-bounded waiver for an advisory."""

    advisory: Ref[Advisory]
    status: Annotated[
        Literal["requested", "approved", "revoked"],
        Field(
            policy=ClaimPolicy(
                evidence_requirement="captured",
                contracts=("waiver.ticket",),
                evidence_stale_after="P7D",
                conflict_result="refuse",
            )
        ),
    ]
    reviewers: list[Ref[Maintainer]] = []


class ReleaseDecision(Subject):
    """Release go/no-go decision."""

    status: Literal["go", "hold", "blocked"]
    advisories: list[Ref[Advisory]] = []


_WAIVER_TICKET_CONTRACT = CaptureContractInput(
    kind="capture_contract",
    capture_contract=CaptureContractInputRecord(
        name="waiver.ticket",
        shape="http_response",
        grade="observed",
    ),
)


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 12, 13, 12, tzinfo=UTC),
    )


def _gen_seq(instance_id: str) -> int:
    instance = get_playbill_manager().get(instance_id)
    with instance.accepted_history_reader() as history:
        return int(history.sequence)


def _assert_readback_matches_resolved(
    cx: Cruxible,
    coord: AcceptedCoordinate,
    resolved: ResolvedAuthoringMap,
) -> None:
    """Verify every ClaimType and SubjectKind in ``resolved`` against independent readback."""
    snap = cx.at(coord)
    assert len(resolved.claim_types) > 0
    assert len(resolved.subject_kinds) > 0

    for predicate, res_ct in resolved.claim_types.items():
        got = snap.get(f"ClaimType:{predicate}", detail="proof")
        assert isinstance(got.value, Mapping)
        envelope = got.value.get("envelope")
        assert isinstance(envelope, Mapping)
        readback_ct = ClaimType.model_validate(envelope)
        assert res_ct.claim_type == readback_ct
        assert res_ct.digest == claim_type_digest(readback_ct).tagged
        assert canonical_bytes(res_ct.claim_type.model_dump(mode="json")) == canonical_bytes(
            readback_ct.model_dump(mode="json")
        )
        assert res_ct.coordinate == coord

    for kind_name, res_sk in resolved.subject_kinds.items():
        got = snap.get(f"SubjectKind:{kind_name}", detail="proof")
        assert isinstance(got.value, Mapping)
        envelope = got.value.get("envelope")
        assert isinstance(envelope, Mapping)
        readback_sk = SubjectKind.model_validate(envelope)
        assert res_sk.artifact == readback_sk
        assert res_sk.digest == subject_kind_digest(readback_sk).tagged
        assert canonical_bytes(res_sk.artifact.model_dump(mode="json")) == canonical_bytes(
            readback_sk.model_dump(mode="json")
        )
        assert res_sk.coordinate == coord


def test_dry_run_accepted_receipt_readback_and_policy_review_end_to_end(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Verify dry-run -> accept + readback -> targeted revise -> proposal review -> approve."""
    client, instance_id, reviewer_key_path = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")
    gen_start = _gen_seq(instance_id)

    # 1. Dry-run plan: zero writes, complete resolved definitions & per-value attribution.
    with cx.tx(because="Preview release governance schema", dry_run=True) as preview:
        preview.add_definitions(_WAIVER_TICKET_CONTRACT)
        preview.schema(Maintainer, Advisory, Waiver, ReleaseDecision)

    assert _gen_seq(instance_id) == gen_start
    assert preview.receipt is not None
    assert preview.receipt.status == "would_accept"
    assert preview.receipt.accepted_coordinate is None
    assert preview.receipt.resolved.coordinate is None
    assert preview.receipt.resolved.base_coordinate is not None

    waiver_status_preview = preview.receipt.resolved["waiver.status"]
    assert isinstance(waiver_status_preview, ResolvedClaimType)
    assert waiver_status_preview.action == "created"
    assert waiver_status_preview.coordinate is None
    assert waiver_status_preview.evidence_stale_after == "P7D"
    assert waiver_status_preview.conflict_result == "refuse"
    assert waiver_status_preview.evidence_requirement == "captured"
    assert waiver_status_preview.contracts == ("waiver.ticket",)
    assert waiver_status_preview.attribution["conflict_result"] == "explicit"
    assert waiver_status_preview.attribution["resolution_policy.conflict_result"] == "explicit"
    assert waiver_status_preview.attribution["resolution_policy.selector"] == "defaulted"
    assert waiver_status_preview.attribution["precedence"] == "defaulted"
    assert waiver_status_preview.attribution["precedence.roles"] == "defaulted"
    assert waiver_status_preview.attribution["evidence_stale_after"] == "explicit"
    assert waiver_status_preview.attribution["evidence_requirement"] == "explicit"
    assert waiver_status_preview.attribution["contracts"] == "explicit"
    assert waiver_status_preview.attribution["value_type"] == "inferred"
    assert waiver_status_preview.attribution["enum_members"] == "inferred"
    assert waiver_status_preview.attribution["cardinality"] == "inferred"
    assert waiver_status_preview.attribution["predicate"] == "inferred"

    waiver_reviewers_preview = preview.receipt.resolved["waiver.reviewers"]
    assert isinstance(waiver_reviewers_preview, ResolvedClaimType)
    assert waiver_reviewers_preview.attribution["ref_target_kind"] == "inferred"
    assert waiver_reviewers_preview.attribution["cardinality"] == "inferred"

    waiver_kind_preview = preview.receipt.resolved["waiver"]
    assert isinstance(waiver_kind_preview, ResolvedSubjectKind)
    assert waiver_kind_preview.action == "created"
    assert waiver_kind_preview.attribution["kind"] == "inferred"
    assert waiver_kind_preview.attribution["keys"] == "inferred"
    assert waiver_kind_preview.attribution["identity_rule"] == "inferred"
    assert waiver_kind_preview.attribution["description"] == "inferred"

    maintainer_kind_preview = preview.receipt.resolved["maintainer"]
    assert isinstance(maintainer_kind_preview, ResolvedSubjectKind)
    assert maintainer_kind_preview.attribution["keys"] == "explicit"
    assert maintainer_kind_preview.attribution["identity_rule"] == "explicit"
    assert maintainer_kind_preview.keys == ("maintainer.handle",)

    # Qualified identity lookup works alongside short names, and to_dict() is serializable.
    assert preview.receipt.resolved["ClaimType:waiver.status"] == waiver_status_preview
    assert preview.receipt.resolved["SubjectKind:waiver"] == waiver_kind_preview
    preview_dict = preview.receipt.resolved.to_dict()
    assert preview_dict["coordinate"] is None
    assert preview_dict["definitions"]["waiver.status"]["evidence_stale_after"] == "P7D"
    assert (
        preview_dict["definitions"]["waiver.status"]["attribution"]["conflict_result"] == "explicit"
    )

    # 2. Accepted receipt: pinned to accepted_coordinate & verified against independent readback.
    with cx.tx(because="Install release governance schema") as tx:
        tx.add_definitions(_WAIVER_TICKET_CONTRACT)
        tx.schema(Maintainer, Advisory, Waiver, ReleaseDecision)

    assert _gen_seq(instance_id) == gen_start + 1
    assert tx.receipt is not None
    assert tx.receipt.status == "accepted"
    coord_0 = tx.receipt.accepted_coordinate
    assert isinstance(coord_0, AcceptedCoordinate)
    assert tx.receipt.resolved.coordinate == coord_0
    assert tx.receipt.resolved["waiver.status"].evidence_stale_after == "P7D"
    assert tx.receipt.resolved["waiver.status"].conflict_result == "refuse"
    _assert_readback_matches_resolved(cx, coord_0, tx.receipt.resolved)

    # 3. Re-running unchanged schema produces status="unchanged" with unchanged resolved entries.
    with cx.tx(because="No-op schema check") as noop_tx:
        noop_tx.schema(Waiver)

    assert noop_tx.receipt is not None
    assert noop_tx.receipt.status == "unchanged"
    assert noop_tx.receipt.resolved["waiver.status"].action == "unchanged"
    assert noop_tx.receipt.resolved["waiver.status"].evidence_stale_after == "P7D"
    assert noop_tx.receipt.resolved.coordinate == coord_0

    # 4. Targeted policy revision: change ONLY evidence_stale_after -> "P1D".
    class WaiverStrictFreshness(Subject):
        kind = "waiver"
        status: Annotated[
            Literal["requested", "approved", "revoked"],
            Field(policy=ClaimPolicy(evidence_stale_after="P1D")),
        ]

    # 4a. Dry-run revision shows explicit vs inherited origins & exact freshness delta.
    with cx.tx(because="Preview tighter waiver freshness", dry_run=True) as rev_preview:
        rev_preview.schema(WaiverStrictFreshness)

    assert _gen_seq(instance_id) == gen_start + 1
    assert rev_preview.receipt is not None
    assert rev_preview.receipt.status == "would_accept"
    rev_ct_preview = rev_preview.receipt.resolved["waiver.status"]
    assert isinstance(rev_ct_preview, ResolvedClaimType)
    assert rev_ct_preview.action == "revised"
    assert rev_ct_preview.evidence_stale_after == "P1D"
    assert rev_ct_preview.conflict_result == "refuse"
    assert rev_ct_preview.evidence_requirement == "captured"
    assert rev_ct_preview.contracts == ("waiver.ticket",)
    assert rev_ct_preview.attribution["evidence_stale_after"] == "explicit"
    assert rev_ct_preview.attribution["conflict_result"] == "inherited"
    assert rev_ct_preview.attribution["precedence"] == "inherited"
    assert rev_ct_preview.attribution["evidence_requirement"] == "inherited"
    assert rev_ct_preview.attribution["contracts"] == "inherited"
    assert len(rev_ct_preview.policy_deltas) == 1
    assert rev_ct_preview.policy_deltas[0] == PolicyAuthorityDelta(
        target="waiver.status",
        field="evidence_stale_after",
        category="freshness",
        before="P7D",
        after="P1D",
        summary="waiver.status evidence_stale_after: 'P7D' -> 'P1D'",
    )

    # 4b. Submit held proposal (accept="never") and inspect cx.proposal(pid).review().
    with cx.tx(because="Tighten waiver freshness to 24h for release week", accept="never") as p_tx:
        p_tx.schema(WaiverStrictFreshness)

    assert _gen_seq(instance_id) == gen_start + 1
    assert p_tx.receipt is not None
    assert p_tx.receipt.status == "proposed"
    assert p_tx.receipt.accepted_coordinate is None
    assert p_tx.receipt.proposal_id is not None

    # Accepted state stays at coord_0 until reviewed and approved.
    still_at_coord_0 = cx.at(coord_0).get("ClaimType:waiver.status", detail="proof")
    assert isinstance(still_at_coord_0.value, Mapping)
    accepted_before = ClaimType.model_validate(still_at_coord_0.value["envelope"])
    assert accepted_before.evidence_freshness is not None
    assert accepted_before.evidence_freshness.stale_after.microseconds == 7 * 86_400_000_000

    proposal = cx.proposal(p_tx.receipt.proposal_id)
    policy_review = proposal.review()
    assert isinstance(policy_review, ReviewedProposal)
    assert isinstance(policy_review, ResolvedReviewedProposal)

    # Verify dataclasses.replace compatibility preserved on subclass.
    replaced = dataclasses.replace(policy_review, candidate_digest=policy_review.candidate_digest)
    assert isinstance(replaced, ResolvedReviewedProposal)

    reviewed_ct = policy_review.resolved["waiver.status"]
    assert isinstance(reviewed_ct, ResolvedClaimType)
    assert reviewed_ct.action == "revised"
    assert reviewed_ct.coordinate is None
    assert reviewed_ct.base_coordinate is not None
    assert reviewed_ct.evidence_stale_after == "P1D"
    assert reviewed_ct.conflict_result == "refuse"
    assert reviewed_ct.evidence_requirement == "captured"
    assert reviewed_ct.contracts == ("waiver.ticket",)
    assert reviewed_ct.attribution["evidence_stale_after"] == "explicit"
    assert reviewed_ct.attribution["conflict_result"] == "inherited"
    assert reviewed_ct.attribution["precedence"] == "inherited"
    assert reviewed_ct.attribution["evidence_requirement"] == "inherited"
    assert reviewed_ct.attribution["contracts"] == "inherited"

    assert len(policy_review.policy_deltas) == 1
    delta = policy_review.policy_deltas[0]
    assert delta.target == "waiver.status"
    assert delta.field == "evidence_stale_after"
    assert delta.category == "freshness"
    assert delta.before == "P7D"
    assert delta.after == "P1D"
    formatted = policy_review.format_policy_deltas()
    assert "[freshness]" in formatted
    assert "waiver.status" in formatted
    assert "P7D" in formatted
    assert "P1D" in formatted

    # 4c. Approve and activate using the exact reviewed proposal, then verify readback parity.
    signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=reviewer_key_path,
        expected_public_key=public_key_hex_from_private_file(reviewer_key_path),
        forbidden_roots=(),
    )
    approval_receipt = proposal.approve(signer=signer, reviewed=policy_review)
    assert _gen_seq(instance_id) == gen_start + 2
    activation = getattr(approval_receipt, "activation", None)
    assert activation is not None
    coord_1 = activation.accepted_coordinate
    assert isinstance(coord_1, AcceptedCoordinate)
    assert coord_1 != coord_0

    pinned_review_resolved = policy_review.resolved.with_coordinate(coord_1)
    got_after = cx.at(coord_1).get("ClaimType:waiver.status", detail="proof")
    assert isinstance(got_after.value, Mapping)
    readback_after = ClaimType.model_validate(got_after.value["envelope"])
    assert pinned_review_resolved["waiver.status"].claim_type == readback_after
    assert (
        pinned_review_resolved["waiver.status"].digest == claim_type_digest(readback_after).tagged
    )


def test_proposal_review_highlights_multi_category_policy_and_authority_deltas(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Proposal review highlights roles, conflict_result, precedence, and CLEAR freshness deltas."""
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Install initial waiver schema") as init_tx:
        init_tx.add_definitions(_WAIVER_TICKET_CONTRACT)
        init_tx.schema(Maintainer, Advisory, Waiver)

    assert init_tx.receipt is not None
    assert init_tx.receipt.status == "accepted"

    class WaiverMultiPolicyEdit(Subject):
        kind = "waiver"
        status: Annotated[
            Literal["requested", "approved", "revoked"],
            Field(
                policy=ClaimPolicy(
                    permitted_roles=("normative", "observation"),
                    default_role="normative",
                    conflict_result="unresolved",
                    precedence={"roles": ("observation", "normative", "derivation")},
                    evidence_stale_after=CLEAR,
                )
            ),
        ]

    with cx.tx(because="Broaden waiver roles and relax conflict policy", accept="never") as p_tx:
        p_tx.schema(WaiverMultiPolicyEdit)

    assert p_tx.receipt is not None
    assert p_tx.receipt.proposal_id is not None
    review = cx.proposal(p_tx.receipt.proposal_id).review()

    by_field = {delta.field: delta for delta in review.policy_deltas}
    assert "permitted_roles" in by_field
    assert by_field["permitted_roles"].category == "roles"
    assert by_field["permitted_roles"].after == ("normative", "observation")

    assert "default_role" in by_field
    assert by_field["default_role"].category == "roles"
    assert by_field["default_role"].after == "normative"

    assert "evidence_stale_after" in by_field
    assert by_field["evidence_stale_after"].category == "freshness"
    assert by_field["evidence_stale_after"].before == "P7D"
    assert by_field["evidence_stale_after"].after is None

    assert "resolution_policy.conflict_result" in by_field
    assert by_field["resolution_policy.conflict_result"].category == "resolution"
    assert by_field["resolution_policy.conflict_result"].before == "refuse"
    assert by_field["resolution_policy.conflict_result"].after == "unresolved"

    assert "precedence.roles" in by_field
    assert by_field["precedence.roles"].category == "precedence"
    assert by_field["precedence.roles"].after == ("observation", "normative", "derivation")

    # Untouched siblings stay inherited and emit no spurious deltas.
    assert "evidence_requirement" not in by_field
    assert "precedence.revisable_by_procedures" not in by_field
    assert "resolution_policy.selector" not in by_field
    res_ct = review.resolved["waiver.status"]
    assert res_ct.attribution["evidence_requirement"] == "inherited"
    assert res_ct.attribution["precedence.revisable_by_procedures"] == "inherited"
    assert res_ct.attribution["resolution_policy.selector"] == "inherited"
    assert res_ct.attribution["evidence_stale_after"] == "explicit"
    assert res_ct.attribution["conflict_result"] == "explicit"


def test_proposal_review_for_new_schema_creation_has_attribution_and_no_deltas(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Initial schema proposal review exposes created definitions, attribution, and zero deltas."""
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Propose initial schema for review", accept="never") as p_tx:
        p_tx.add_definitions(_WAIVER_TICKET_CONTRACT)
        p_tx.schema(Maintainer, Advisory, Waiver)

    assert p_tx.receipt is not None
    assert p_tx.receipt.status == "proposed"
    assert p_tx.receipt.proposal_id is not None

    review = cx.proposal(p_tx.receipt.proposal_id).review()
    assert isinstance(review, ResolvedReviewedProposal)
    assert review.policy_deltas == ()
    assert review.format_policy_deltas() == "No ClaimType policy or authority deltas."

    waiver_ct = review.resolved["waiver.status"]
    assert isinstance(waiver_ct, ResolvedClaimType)
    assert waiver_ct.action == "created"
    assert waiver_ct.evidence_stale_after == "P7D"
    assert waiver_ct.conflict_result == "refuse"
    assert waiver_ct.attribution["conflict_result"] == "explicit"
    assert waiver_ct.attribution["evidence_stale_after"] == "explicit"
    assert waiver_ct.attribution["precedence"] == "defaulted"
    assert waiver_ct.attribution["contracts"] == "explicit"

    waiver_sk = review.resolved["waiver"]
    assert isinstance(waiver_sk, ResolvedSubjectKind)
    assert waiver_sk.action == "created"
    assert waiver_sk.attribution["keys"] == "inferred"

    maintainer_sk = review.resolved["maintainer"]
    assert isinstance(maintainer_sk, ResolvedSubjectKind)
    assert maintainer_sk.action == "created"
    assert maintainer_sk.attribution["keys"] == "explicit"


def test_resolved_authoring_map_extensibility_protocol_and_public_exports() -> None:
    """ResolvedAuthoringMap accepts future definition types (e.g. pipelines/mandates) cleanly."""

    @dataclass(frozen=True)
    class _StubResolvedMandate:
        name: str
        attribution: Mapping[str, Literal["explicit", "defaulted", "inferred", "inherited"]]
        coordinate: AcceptedCoordinate | None = None
        base_coordinate: AcceptedCoordinate | None = None
        policy_deltas: tuple[PolicyAuthorityDelta, ...] = ()

        @property
        def kind(self) -> str:
            return "procedure_mandate"

        @property
        def identity(self) -> str:
            return f"ProcedureMandate:{self.name}"

        @property
        def action(self) -> Literal["created", "revised", "unchanged", "retired"]:
            return "created"

        def with_coordinate(
            self,
            coordinate: AcceptedCoordinate | None,
            *,
            base_coordinate: AcceptedCoordinate | None = None,
        ) -> _StubResolvedMandate:
            return _StubResolvedMandate(
                name=self.name,
                attribution=self.attribution,
                coordinate=coordinate,
                base_coordinate=(
                    base_coordinate if base_coordinate is not None else self.base_coordinate
                ),
                policy_deltas=self.policy_deltas,
            )

        def to_dict(self) -> dict[str, Any]:
            return {
                "kind": self.kind,
                "identity": self.identity,
                "name": self.name,
                "attribution": dict(self.attribution),
            }

    stub = _StubResolvedMandate(
        name="release_gate_mandate",
        attribution={"grants": "explicit", "expires_at": "explicit", "scope": "inferred"},
    )
    assert isinstance(stub, ResolvedAuthoringDefinition)

    resolved_map = ResolvedAuthoringMap((stub,))
    assert "release_gate_mandate" in resolved_map
    assert "ProcedureMandate:release_gate_mandate" in resolved_map
    assert resolved_map["release_gate_mandate"] is stub
    assert resolved_map["ProcedureMandate:release_gate_mandate"] is stub
    assert resolved_map.to_dict()["definitions"]["release_gate_mandate"]["kind"] == (
        "procedure_mandate"
    )

    # All primary public symbols are exported cleanly from cruxible_client.
    for symbol in (
        "CLEAR",
        "ClaimPolicy",
        "PolicyAuthorityDelta",
        "ResolvedAuthoringDefinition",
        "ResolvedAuthoringMap",
        "ResolvedClaimType",
        "ResolvedReviewedProposal",
        "ResolvedSubjectKind",
    ):
        assert symbol in cruxible_client.__all__
        assert getattr(cruxible_client, symbol) is not None
