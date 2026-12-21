"""Regression tests for ClaimType migration/expansion with already-retired Claims
of retired Subjects (and retired object Subjects), via both claim_type_migrate
and cx.tx() / tx.schema()."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Field, Ref, Subject
from cruxible_client.contracts import (
    ClaimTypeMigrationPreflight as ClientClaimTypeMigrationPreflight,
)
from cruxible_client.contracts import (
    ClaimTypeMigrationResult as ClientClaimTypeMigrationResult,
)
from cruxible_client.contracts.artifacts import ArtifactLifecycle
from cruxible_client.contracts.authoring.inputs import (
    LineInput,
    ProcedureInput,
    ProcedureMandateInput,
)
from cruxible_client.contracts.authoring.models import MandateScopeAuthoring
from cruxible_client.contracts.claim_types import (
    claim_type_digest,
    claim_type_path,
    parse_claim_type,
)
from cruxible_client.contracts.claims import (
    LiteralClaimObject,
    claim_artifact_digest,
    parse_claim,
)
from cruxible_client.contracts.get_reads import GetClaimTypeCard, GetMandateCard, GetSubjectCard
from cruxible_client.contracts.procedures.authored import ClaimsStep, ReadStep
from cruxible_client.contracts.shapes import EnumType
from cruxible_client.contracts.subjects import parse_subject, subject_digest, subject_path
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.claims.claim_type_migrations import (
    ClaimTypeDependentDisposition,
    ClaimTypeMigrationIncomplete,
    ClaimTypeMigrationRequest,
    service_migrate_claim_type,
)
from cruxible_core.proposals.proposals import AuthenticatedActor
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from tests.support.procedures import procedure_spec, ref
from tests.test_server.conftest import playbill_http  # noqa: F401


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
    )


def _setup_workspace_file(workspace: Path, rel_path: str, content: str) -> Path:
    target = workspace / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _verify_cold_replay(instance: PlaybillInstance, tmp_path: Path) -> None:
    """Copy the instance without projections or exhaust and verify genesis-rooted replay."""
    replay_root = tmp_path / "cold-replay"
    # Upkeep after a write can pack refs and prune their loose files mid-copy.
    instance.settled_workspace_advertisement()
    shutil.copytree(
        instance.root,
        replay_root,
        ignore=shutil.ignore_patterns(
            # Temporary Git pack pins can disappear once the ref is durable.
            # Copy the pack and its index, never the writer's transient pin.
            "projections",
            "leases",
            "exhaust",
            "*-journal",
            "*-wal",
            "*-shm",
            "pack-*.keep",
            "tmp_pack_*",
            "tmp_idx_*",
            "*.lock",
        ),
    )
    (replay_root / "projections").mkdir(exist_ok=True)
    (replay_root / "leases").mkdir(exist_ok=True)
    (replay_root / "exhaust").mkdir(exist_ok=True)
    reopened = PlaybillInstance.open(replay_root, trust_root=instance.trust_root)
    reopened_coord = reopened.accepted_coordinate()
    live_coord = instance.accepted_coordinate()
    assert reopened_coord.git_oid == live_coord.git_oid
    assert reopened_coord.semantic_root == live_coord.semantic_root
    assert reopened_coord.generation_root == live_coord.generation_root


def test_e2e_tx_schema_and_migrate_endpoint_with_retired_subject_and_mandate(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Live daemon E2E: create Subject + Claim (with v2 file Capture) + duplicate Subject
    + ProcedureMandate -> retire duplicate Subject (retiring its Claim) -> widen enum
    via both cx.tx()/tx.schema() AND HTTP migrate_claim_type -> assert acceptance,
    historical readback at pre-migration coordinate, live post-migration readback,
    and genesis-rooted ledger replay."""
    client, instance_id, _reviewer_key = playbill_http
    ws = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, ws)
    _setup_workspace_file(ws, "feed.json", '{"adv": "ADV-015", "status": "affected"}\n')

    class AdvisoryV1(Subject):
        kind: ClassVar[str] = "advisory"
        status: Annotated[
            Literal["affected", "not_affected"],
            Field(role="normative", permitted_roles=("normative", "observation")),
        ]
        title: Annotated[
            str,
            Field(role="normative", permitted_roles=("normative", "observation")),
        ]

    # 1. Seed schema, two Subjects (live + duplicate), and a Line + Mandate over advisory.status.
    with cx.tx(because="Seed AdvisoryV1 schema") as tx:
        tx.schema(AdvisoryV1)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    with cx.tx(because="Create live and duplicate advisories with v2 file capture") as tx:
        tx.put(AdvisoryV1(id="adv-015", status="affected", title="ADV-015"), cite="feed.json")
        tx.put(
            AdvisoryV1(id="adv-004-dup", status="not_affected", title="ADV-004-DUP"),
            cite="feed.json",
        )
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    instance = get_playbill_manager().get(instance_id)
    tree_live = instance.tree_at(instance.accepted_coordinate().git_oid)
    dup_sub_live_digest = subject_digest(
        parse_subject(
            tree_live[subject_path("advisory", "adv-004-dup")],
            path=subject_path("advisory", "adv-004-dup"),
        )
    ).tagged
    dup_card_live = cx.get("advisory/adv-004-dup").value
    assert isinstance(dup_card_live, GetSubjectCard)
    dup_status_claim_id = next(c.claim for c in dup_card_live.claims if c.predicate == "status")
    assert isinstance(dup_status_claim_id, str)
    # Resolve full claim ID from the accepted tree.
    dup_status_claim_path = next(
        p
        for p in tree_live
        if p.startswith("claims/")
        and parse_claim(tree_live[p], path=p).statement.predicate == "advisory.status"
        and parse_claim(tree_live[p], path=p).statement.subject.artifact_path
        == subject_path("advisory", "adv-004-dup")
    )

    # Stage a pipeline query, Procedure, Line, and Mandate scoping advisory.status.
    pipe = cx.pipeline(
        "adv.sync",
        inputs=[cx.state_input("all_adv", model=AdvisoryV1)],
        outputs=AdvisoryV1.emit(cx, role="normative"),
    )
    with cx.tx(because="Stage pipeline query") as tx:
        tx.stage(pipe)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    proc_spec = procedure_spec(
        procedure="adv.sync.proc",
        input={},
        output={},
        steps=[
            ReadStep(read="rows", query="adv.sync.state.all_adv"),
            ClaimsStep(
                for_each=ref("$steps.rows.rows"),
                subject={"kind": "advisory", "key": {"id": "adv-015"}, "create": "never"},
                claims=[{"type": "advisory.status", "value": "affected", "role": "normative"}],
            ),
        ],
    )
    with cx.tx(because="Author Procedure, Line, and Mandate scoping advisory.status") as tx:
        tx.add_definitions(
            ProcedureInput(kind="procedure", spec=proc_spec),
            LineInput(
                kind="line",
                name="adv.sync.line",
                procedure_name="adv.sync.proc",
                max_authority="settle",
            ),
            ProcedureMandateInput(
                kind="procedure_mandate",
                name="m1-adv",
                line_name="adv.sync.line",
                grants="settle",
                namespace=("claims",),
                valid_from=datetime.now(UTC) - timedelta(days=1),
                expires_at=datetime.now(UTC) + timedelta(days=30),
                scope=(
                    MandateScopeAuthoring.model_validate(
                        {
                            "claim_type": "ClaimType:advisory.status",
                            "changes": {
                                "create": {"basis": ["extracted", "derived"]},
                                "revise": {"basis": ["extracted", "derived"]},
                            },
                            "binds": "subject",
                        }
                    ),
                ),
            ),
        )
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    # 2. Retire duplicate Subject (which retires its live Claims in the same change).
    with cx.tx(because="Retire duplicate advisory and its Claims") as tx:
        tx.retire("advisory/adv-004-dup", reason="superseded")
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    dup_before = cx.get("advisory/adv-004-dup").value
    assert isinstance(dup_before, GetSubjectCard)
    assert dup_before.lifecycle == "retired"

    pre_tx_coord = instance.accepted_coordinate()
    tree_pre_tx = instance.tree_at(pre_tx_coord.git_oid)
    dup_sub_retired = parse_subject(
        tree_pre_tx[subject_path("advisory", "adv-004-dup")],
        path=subject_path("advisory", "adv-004-dup"),
    )
    assert dup_sub_retired.lifecycle.state == "retired"
    assert dup_sub_retired.lifecycle.predecessor_digest == dup_sub_live_digest
    dup_claim_pre = parse_claim(tree_pre_tx[dup_status_claim_path], path=dup_status_claim_path)
    assert dup_claim_pre.lifecycle.state == "retired"
    assert dup_claim_pre.backing.referent_context.subject_content_digest == dup_sub_live_digest

    # 3. Widen enum via cx.tx() + tx.schema() (carries live Claims, retired Claims, and Mandate).
    class AdvisoryV2(Subject):
        kind: ClassVar[str] = "advisory"
        status: Annotated[
            Literal["affected", "not_affected", "not_imported", "version_safe"],
            Field(role="normative", permitted_roles=("normative", "observation")),
        ]
        title: Annotated[
            str,
            Field(role="normative", permitted_roles=("normative", "observation")),
        ]

    with cx.tx(because="Widen advisory.status enum via tx.schema") as tx:
        tx.schema(AdvisoryV2)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    # Write a value using one of the newly added enum members.
    with cx.tx(because="Move adv-015 to version_safe") as tx:
        tx.put(AdvisoryV2(id="adv-015", status="version_safe", title="ADV-015"), cite="feed.json")
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    post_tx_coord = instance.accepted_coordinate()

    # Historical readback at pre-migration coordinate still shows old enum + old value.
    pre_ct = cx.get("ClaimType:advisory.status", at=pre_tx_coord.git_oid).value
    assert isinstance(pre_ct, GetClaimTypeCard)
    assert pre_ct.members == ("affected", "not_affected")
    pre_adv = cx.get("advisory/adv-015", at=pre_tx_coord.git_oid).value
    assert isinstance(pre_adv, GetSubjectCard)
    assert {c.predicate: c.value for c in pre_adv.claims}["status"] == "affected"

    # Live readback shows widened enum, updated live value, carried Mandate, and retired dup.
    post_ct = cx.get("ClaimType:advisory.status").value
    assert isinstance(post_ct, GetClaimTypeCard)
    assert post_ct.members is not None and "version_safe" in post_ct.members
    post_adv = cx.get("advisory/adv-015").value
    assert isinstance(post_adv, GetSubjectCard)
    assert {c.predicate: c.value for c in post_adv.claims}["status"] == "version_safe"
    post_mandate = cx.get("ProcedureMandate:m1-adv").value
    assert isinstance(post_mandate, GetMandateCard)
    assert post_mandate.state == "active"
    post_dup = cx.get("advisory/adv-004-dup").value
    assert isinstance(post_dup, GetSubjectCard)
    assert post_dup.lifecycle == "retired"

    # Retired Claim preserved its accepted pre-retirement Subject digest and pin.
    tree_post_tx = instance.tree_at(post_tx_coord.git_oid)
    dup_claim_post_tx = parse_claim(tree_post_tx[dup_status_claim_path], path=dup_status_claim_path)
    assert dup_claim_post_tx.lifecycle.state == "retired"
    assert dup_claim_post_tx.backing.referent_context.subject_content_digest == dup_sub_live_digest
    subject_pins = [p for p in dup_claim_post_tx.pins if p.role == "subject"]
    assert len(subject_pins) == 1
    assert subject_pins[0].artifact_digest == dup_sub_live_digest

    # 4. Now widen a second time via the HTTP claim_type_migrate endpoint (verifies
    # producer_receipt_resolver wiring with v2 file captures + retired Claim + Mandate).
    ct_v2 = parse_claim_type(
        tree_post_tx[claim_type_path("advisory.status")],
        path=claim_type_path("advisory.status"),
    )
    ct_v3 = ct_v2.model_copy(
        update={
            "value": EnumType(
                members=(
                    "affected",
                    "not_affected",
                    "not_imported",
                    "version_safe",
                    "mitigated_by_control",
                ),
            ),
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_type_digest(ct_v2).tagged,
            ),
        }
    )
    transport = cx._client  # noqa: SLF001
    preflight = transport.migrate_claim_type(
        instance_id,
        request={
            "mode": "preflight",
            "successor": ct_v3.model_dump(mode="json"),
        },
    )
    assert isinstance(preflight, ClientClaimTypeMigrationPreflight)
    assert any(
        item["identity"] == {"kind": "ProcedureMandate", "name": "m1-adv"}
        for item in preflight.dependents
    )
    assert any(item["path"] == dup_status_claim_path for item in preflight.dependents)

    submitted = transport.migrate_claim_type(
        instance_id,
        request={
            "mode": "submit",
            "successor": ct_v3.model_dump(mode="json"),
            "dependents": [
                {
                    "identity": item["identity"],
                    "disposition": "successor",
                }
                for item in preflight.dependents
            ],
            "accept": "if_allowed",
        },
    )
    assert isinstance(submitted, ClientClaimTypeMigrationResult)
    assert submitted.proposal.outcome is not None
    assert submitted.proposal.outcome.status == "landed"

    # Confirm post-migrate readback and pre-second-migration historical coordinate.
    final_ct = cx.get("ClaimType:advisory.status").value
    assert isinstance(final_ct, GetClaimTypeCard)
    assert final_ct.members is not None and "mitigated_by_control" in final_ct.members
    mid_ct = cx.get("ClaimType:advisory.status", at=post_tx_coord.git_oid).value
    assert isinstance(mid_ct, GetClaimTypeCard)
    assert mid_ct.members is not None and "mitigated_by_control" not in mid_ct.members

    tree_final = instance.tree_at(instance.accepted_coordinate().git_oid)
    dup_claim_final = parse_claim(tree_final[dup_status_claim_path], path=dup_status_claim_path)
    assert dup_claim_final.lifecycle.state == "retired"
    assert dup_claim_final.statement.claim_type_digest == claim_type_digest(ct_v3).tagged
    assert dup_claim_final.backing.referent_context.subject_content_digest == dup_sub_live_digest

    # 5. Cold genesis-rooted ledger replay reproduces every generation cleanly.
    _verify_cold_replay(instance, tmp_path)


def test_retired_claim_on_retired_object_subject_migrates_cleanly(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Expanding a Subject-valued ClaimType also accepts already-retired Claims
    whose object Subject shell was already retired."""
    client, instance_id, _reviewer_key = playbill_http
    ws = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, ws)
    _setup_workspace_file(ws, "links.json", '{"adv": "adv-1", "pkg": "pkg-dup"}\n')

    class Pkg(Subject):
        kind: ClassVar[str] = "package"
        name: Annotated[
            str,
            Field(role="normative", permitted_roles=("normative", "observation")),
        ]

    class Svc(Subject):
        kind: ClassVar[str] = "service"
        name: Annotated[
            str,
            Field(role="normative", permitted_roles=("normative", "observation")),
        ]

    class AdvisoryLinkV1(Subject):
        kind: ClassVar[str] = "advisory"
        target: Annotated[
            Ref[Pkg],
            Field(role="normative", permitted_roles=("normative", "observation")),
        ]

    with cx.tx(because="Seed subject-link schema") as tx:
        tx.schema(Pkg, Svc, AdvisoryLinkV1)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    with cx.tx(because="Create advisory linked to duplicate package") as tx:
        tx.put(Pkg(id="pkg-dup", name="dup-pkg"), cite="links.json")
        tx.put(AdvisoryLinkV1(id="adv-1", target="package/pkg-dup"), cite="links.json")
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    instance = get_playbill_manager().get(instance_id)
    tree_live = instance.tree_at(instance.accepted_coordinate().git_oid)
    pkg_live_digest = subject_digest(
        parse_subject(
            tree_live[subject_path("package", "pkg-dup")],
            path=subject_path("package", "pkg-dup"),
        )
    ).tagged
    link_claim_path = next(
        p
        for p in tree_live
        if p.startswith("claims/")
        and parse_claim(tree_live[p], path=p).statement.predicate == "advisory.target"
    )
    link_claim_id = parse_claim(tree_live[link_claim_path], path=link_claim_path).identity.name

    # Retire the object Subject and the link Claim in one change.
    with cx.tx(because="Retire duplicate package and link Claim") as tx:
        tx.retire("package/pkg-dup", reason="superseded")
        tx.retire(link_claim_id, reason="superseded")
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    # Widen advisory.target to admit both package and service object Subjects via tx.schema.
    class AdvisoryLinkV2(Subject):
        kind: ClassVar[str] = "advisory"
        target: Annotated[
            Ref[Pkg | Svc],
            Field(role="normative", permitted_roles=("normative", "observation")),
        ]

    with cx.tx(because="Widen advisory.target object kinds") as tx:
        tx.schema(AdvisoryLinkV2)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    post_tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    after_claim = parse_claim(post_tree[link_claim_path], path=link_claim_path)
    assert after_claim.lifecycle.state == "retired"
    assert after_claim.backing.referent_context.object_content_digest == pkg_live_digest
    object_pins = [p for p in after_claim.pins if p.role == "object-subject"]
    assert len(object_pins) == 1
    assert object_pins[0].artifact_digest == pkg_live_digest

    _verify_cold_replay(instance, tmp_path)


def test_live_claim_stale_subject_and_retired_mutation_still_refused(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Negative guardrails: live Claims still require exact current Subject digests,
    and retired Claims cannot mutate their value or Subject digest during migration."""
    client, instance_id, _reviewer_key = playbill_http
    ws = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, ws)
    _setup_workspace_file(ws, "feed.json", '{"status": "affected"}\n')

    class Advisory(Subject):
        kind: ClassVar[str] = "advisory"
        status: Annotated[
            Literal["affected", "not_affected"],
            Field(role="normative", permitted_roles=("normative", "observation")),
        ]

    with cx.tx(because="Seed Advisory") as tx:
        tx.schema(Advisory)
    with cx.tx(because="Create live and duplicate advisories") as tx:
        tx.put(Advisory(id="adv-live", status="affected"), cite="feed.json")
        tx.put(Advisory(id="adv-dup", status="not_affected"), cite="feed.json")
    instance = get_playbill_manager().get(instance_id)
    tree_live = instance.tree_at(instance.accepted_coordinate().git_oid)
    dup_sub_live_digest = subject_digest(
        parse_subject(
            tree_live[subject_path("advisory", "adv-dup")],
            path=subject_path("advisory", "adv-dup"),
        )
    ).tagged

    with cx.tx(because="Retire duplicate advisory and its Claim") as tx:
        tx.retire("advisory/adv-dup", reason="superseded")

    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    ct_path = claim_type_path("advisory.status")
    ct_before = parse_claim_type(tree[ct_path], path=ct_path)
    ct_after = ct_before.model_copy(
        update={
            "value": EnumType(
                members=("affected", "not_affected", "mitigated_by_control"),
            ),
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_type_digest(ct_before).tagged,
            ),
        }
    )
    ct_after_digest = claim_type_digest(ct_after).tagged

    live_claim = next(
        parse_claim(tree[p], path=p)
        for p in tree
        if p.startswith("claims/")
        and parse_claim(tree[p], path=p).statement.predicate == "advisory.status"
        and parse_claim(tree[p], path=p).statement.subject.artifact_path
        == subject_path("advisory", "adv-live")
    )
    dup_claim = next(
        parse_claim(tree[p], path=p)
        for p in tree
        if p.startswith("claims/")
        and parse_claim(tree[p], path=p).statement.predicate == "advisory.status"
        and parse_claim(tree[p], path=p).statement.subject.artifact_path
        == subject_path("advisory", "adv-dup")
    )
    principals = instance.accepted_principal_registry(instance.accepted_coordinate())
    actor_id = next(p.principal_id for p in principals.principals if p.status == "active")
    actor = AuthenticatedActor(actor_id=actor_id)

    # 1. Retired Claim attempting to mutate its value during ClaimType migration is refused.
    tampered_retired = dup_claim.model_copy(
        update={
            "statement": dup_claim.statement.model_copy(
                update={
                    "claim_type_digest": ct_after_digest,
                    "object": LiteralClaimObject(value="affected"),
                }
            ),
            "pins": tuple(
                p.model_copy(update={"artifact_digest": ct_after_digest})
                if p.role == "claim-type"
                else p
                for p in dup_claim.pins
            ),
            "lifecycle": ArtifactLifecycle(
                state="retired",
                predecessor_digest=claim_artifact_digest(dup_claim).tagged,
            ),
        }
    )
    with pytest.raises(
        ClaimTypeMigrationIncomplete,
        match="subject_context_mismatch|retirement_delta_invalid",
    ):
        service_migrate_claim_type(
            instance,
            request=ClaimTypeMigrationRequest(
                mode="submit",
                successor=ct_after,
                dependents=tuple(
                    sorted(
                        (
                            ClaimTypeDependentDisposition(
                                identity=live_claim.identity,
                                disposition="successor",
                            ),
                            ClaimTypeDependentDisposition(
                                identity=dup_claim.identity,
                                disposition="successor",
                                successor=tampered_retired.model_dump(mode="json"),
                            ),
                        ),
                        key=lambda d: d.identity.qualified.encode("utf-8"),
                    )
                ),
            ),
            actor=actor,
        )

    # 2a. Live Claim pointing to a stale Subject pin is refused at closure.
    stale_live_pin = live_claim.model_copy(
        update={
            "statement": live_claim.statement.model_copy(
                update={"claim_type_digest": ct_after_digest}
            ),
            "backing": live_claim.backing.model_copy(
                update={
                    "referent_context": live_claim.backing.referent_context.model_copy(
                        update={"subject_content_digest": dup_sub_live_digest}
                    )
                }
            ),
            "pins": tuple(
                p.model_copy(update={"artifact_digest": ct_after_digest})
                if p.role == "claim-type"
                else (
                    p.model_copy(update={"artifact_digest": dup_sub_live_digest})
                    if p.role == "subject"
                    else p
                )
                for p in live_claim.pins
            ),
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_artifact_digest(live_claim).tagged,
            ),
        }
    )
    with pytest.raises(ClaimTypeMigrationIncomplete, match="unresolved_pin"):
        service_migrate_claim_type(
            instance,
            request=ClaimTypeMigrationRequest(
                mode="submit",
                successor=ct_after,
                dependents=tuple(
                    sorted(
                        (
                            ClaimTypeDependentDisposition(
                                identity=live_claim.identity,
                                disposition="successor",
                                successor=stale_live_pin.model_dump(mode="json"),
                            ),
                            ClaimTypeDependentDisposition(
                                identity=dup_claim.identity,
                                disposition="successor",
                            ),
                        ),
                        key=lambda d: d.identity.qualified.encode("utf-8"),
                    )
                ),
            ),
            actor=actor,
        )

    # 2b. Live Claim with matching Subject pin but mismatched subject_content_digest
    # is still refused with subject_context_mismatch.
    stale_live_context = live_claim.model_copy(
        update={
            "statement": live_claim.statement.model_copy(
                update={"claim_type_digest": ct_after_digest}
            ),
            "backing": live_claim.backing.model_copy(
                update={
                    "referent_context": live_claim.backing.referent_context.model_copy(
                        update={"subject_content_digest": dup_sub_live_digest}
                    )
                }
            ),
            "pins": tuple(
                p.model_copy(update={"artifact_digest": ct_after_digest})
                if p.role == "claim-type"
                else p
                for p in live_claim.pins
            ),
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_artifact_digest(live_claim).tagged,
            ),
        }
    )
    with pytest.raises(ClaimTypeMigrationIncomplete, match="subject_context_mismatch"):
        service_migrate_claim_type(
            instance,
            request=ClaimTypeMigrationRequest(
                mode="submit",
                successor=ct_after,
                dependents=tuple(
                    sorted(
                        (
                            ClaimTypeDependentDisposition(
                                identity=live_claim.identity,
                                disposition="successor",
                                successor=stale_live_context.model_dump(mode="json"),
                            ),
                            ClaimTypeDependentDisposition(
                                identity=dup_claim.identity,
                                disposition="successor",
                            ),
                        ),
                        key=lambda d: d.identity.qualified.encode("utf-8"),
                    )
                ),
            ),
            actor=actor,
        )
