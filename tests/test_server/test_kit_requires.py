"""A kit that requires a kit: build leaves the required kit's definitions out, add
checks the required kit and every left-out pin, remove refuses under a dependent,
status shows each requirement."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from cruxible_client.contracts.canonical import pretty_canonical_bytes
from cruxible_client.contracts.captures import capture_contract_path, render_capture_contract
from cruxible_client.contracts.claim_types import claim_type_path, render_claim_type
from cruxible_client.contracts.kit_requires import KitRequirement
from cruxible_client.contracts.kits import (
    KitAddRequest,
    KitAutomationTemplate,
    KitBuildRequest,
    KitBundle,
    KitManifest,
    KitReceipt,
    KitRemoveRequest,
    KitRequirementStatus,
)
from cruxible_client.contracts.policies import (
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
)
from cruxible_client.contracts.repairs import HandEditRepair
from cruxible_client.contracts.shapes import (
    Contract,
    contract_digest,
    contract_path,
    render_contract,
)
from cruxible_client.contracts.subject_kinds import render_subject_kind, subject_kind_path
from cruxible_core.errors import RequestRefusedError
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.kits import (
    _read_receipt,
    _retirement,
    build_kit,
    service_add_kit,
    service_build_kit,
    service_kit_status,
    service_remove_kit,
)
from tests.core_support._identity_support import accept_tree
from tests.core_support._light_capture_support import JSON_DECODING, http_contract
from tests.core_support._subject_kind_support import keyed_subject_kind, minted_subject_kind

# These tests install their own small kit named base: no bundled base kit at creation.
from tests.core_support._support import initialize_without_base_kit as initialize_local
from tests.test_e2e.test_skeleton_kev_epss import _claim_type, _key_type

STAMP = "2026-11-12T12:00:00.000000Z"
HIT = Contract.model_validate(
    {"name": "web.search-result", "version": 1, "fields": {"title": "string{max_len: 1024}"}}
)
OTHER = Contract.model_validate({"name": "web.other", "version": 1, "fields": {"n": "int{0..100}"}})
KIND = http_contract(name="web.page-capture", decoding=JSON_DECODING)


def _contract_files(*contracts: Contract) -> dict[str, bytes]:
    return {contract_path(c.name, c.version): render_contract(c) for c in contracts}


def _base(version: str = "1.0.0", *contracts: Contract, kind: bool = True) -> KitBundle:
    tree = _contract_files(*(contracts or (HIT, OTHER)))
    if kind:
        tree[capture_contract_path(KIND.identity.name)] = render_capture_contract(KIND)
    return build_kit(tree, KitBuildRequest(kit_id="base", version=version, owns=("web.",)))


def _instance(root: Path, *kits: KitBundle) -> PlaybillInstance:
    root.mkdir()
    instance, _ = initialize_local(root)
    for bundle in kits:
        assert _add(instance, bundle).status == "accepted"
    return instance


def _add(instance: PlaybillInstance, bundle: KitBundle, **options: object):
    return service_add_kit(
        instance,
        KitAddRequest(bundle=bundle, dry_run=False, **options),
        actor_id="owner",
        timestamp=STAMP,
    )


def _remove(instance: PlaybillInstance, kit_id: str):
    return service_remove_kit(
        instance,
        KitRemoveRequest(kit_id=kit_id, dry_run=False),
        actor_id="owner",
        timestamp=STAMP,
    )


def _build(instance: PlaybillInstance) -> KitBundle:
    return service_build_kit(
        instance, KitBuildRequest(kit_id="acme", version="0.1.0", owns=("acme.",))
    ).bundle


def _row(target: Contract, name: str = "acme.hit-row") -> Contract:
    """A Contract of this kit nesting ``target`` at its exact digest."""

    pin = {"name": target.name, "version": target.version, "digest": contract_digest(target).tagged}
    return Contract.model_validate(
        {
            "name": name,
            "version": 1,
            "fields": {"hit": {"type": {"kind": "contract", "contract": pin}}},
        }
    )


def _receipt(instance: PlaybillInstance, kit_id: str) -> KitReceipt:
    found = _read_receipt(
        instance, instance.tree_at(instance.accepted_coordinate().git_oid), kit_id
    )
    assert found is not None
    return found[1]


@pytest.fixture(scope="module")
def dependent(tmp_path_factory: pytest.TempPathFactory) -> KitBundle:
    """Kit acme 0.1.0, built where base 1.0.0 is installed: it nests base's Contract."""

    publisher = _instance(tmp_path_factory.mktemp("kit-requires") / "publisher", _base())
    accept_tree(publisher, _contract_files(_row(HIT)), name="row")
    return _build(publisher)


def test_build_leaves_the_required_kits_definitions_out_and_requires_it(
    dependent: KitBundle,
) -> None:
    assert dependent.manifest.requires == (KitRequirement(kit_id="base", min_version="1.0.0"),)
    assert sorted(dependent.contents()) == [contract_path("acme.hit-row", 1)]
    rendered = pretty_canonical_bytes(dependent.manifest.model_dump(mode="json"))
    assert (
        b'"requires": [\n    {\n      "kit_id": "base",\n      "min_version": "1.0.0"' in rendered
    )
    # The left-out pin stays in the release, at base's exact digest.
    assert (
        contract_digest(HIT).tagged.encode()
        in dependent.contents()[contract_path("acme.hit-row", 1)]
    )


def test_add_while_the_required_kit_awaits_approval_says_to_approve_it_first(
    tmp_path: Path, dependent: KitBundle
) -> None:
    """coldps-01: under independent approval the base kit waits at a proposal. A kit
    that requires it is refused before anything is proposed, and the repair is that
    proposal's approval, not another `kit add` of the base kit."""

    from cruxible_core.service.kit_resume import record_proposed_kit

    world = _instance(tmp_path / "world")
    request = KitAddRequest(bundle=_base(), dry_run=False, source="bundled")
    proposed = service_add_kit(
        world, request, actor_id="owner", timestamp=STAMP, may_activate=False
    )
    assert proposed.status == "proposed" and proposed.proposal_id is not None
    # What creation records for the base kit it leaves at a proposal.
    record_proposed_kit(world, request, actor_id="owner", proposal_id=proposed.proposal_id)

    with pytest.raises(RequestRefusedError) as refused:
        _add(world, dependent)

    assert refused.value.error_code == "cruxible.kit.requires_missing"
    assert str(refused.value).endswith(
        f"this instance holds none. Kit base awaits approval as proposal {proposed.proposal_id}: "
        "approve it first, then add kit acme again."
    )
    repair = refused.value.repair  # type: ignore[attr-defined]
    assert (repair.operation, repair.arguments) == (
        "cruxible.proposal.approve",
        {"proposal_id": proposed.proposal_id},
    )

    # Review F-016: a pending release below the minimum is not what to approve.
    # Approving base 1.0.0 would land it and leave a kit that needs 2.0.0 blocked.
    from cruxible_core.service.kits import _pending_kit_proposal

    at_minimum = KitRequirement(kit_id="base", min_version="1.0.0")
    above = KitRequirement(kit_id="base", min_version="2.0.0")
    assert _pending_kit_proposal(world, at_minimum) == proposed.proposal_id
    assert _pending_kit_proposal(world, above) is None


def test_an_ordinary_pending_kit_add_is_not_searched_for(
    tmp_path: Path, dependent: KitBundle
) -> None:
    """Review F-016: an ordinary `kit add` that stops at its proposal keeps no resume
    row, and no index names an open proposal by kit. Rather than scan open proposals,
    the refusal for a kit that requires it gives the ordinary repair."""

    world = _instance(tmp_path / "world")
    proposed = service_add_kit(
        world,
        KitAddRequest(bundle=_base(), dry_run=False),
        actor_id="owner",
        timestamp=STAMP,
        may_activate=False,
    )
    assert proposed.status == "proposed" and proposed.proposal_id is not None

    with pytest.raises(RequestRefusedError) as refused:
        _add(world, dependent)

    assert refused.value.error_code == "cruxible.kit.requires_missing"
    assert "awaits approval" not in str(refused.value)
    assert refused.value.repair.operation == "cruxible.kit.add"  # type: ignore[attr-defined]


@pytest.mark.parametrize("others", [2, 40])
def test_the_pending_kit_check_reads_one_resume_row_whatever_else_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, others: int
) -> None:
    """Review F-004: the check built every kit's resume status and every wait row to
    find one kit's. It reads that kit's row by key: the same work at both sizes."""

    from cruxible_core.service import kit_resume
    from cruxible_core.service.kits import _pending_kit_proposal

    world = _instance(tmp_path / "world")
    with kit_resume.retained_records(world, write=True) as connection:
        assert connection is not None
        connection.executemany(
            "INSERT INTO kit_resumes (kit_id,version,request_digest,actor_id,recorded_at,"
            "recorded_head,state,proposal_id,detail,source) "
            "VALUES (?,'1.0.0','sha256:x','owner','t','h','proposed',?,NULL,NULL)",
            [(f"kit-{n}", f"sha256:{n:064x}") for n in range(others)],
        )
        connection.executemany(
            "INSERT INTO kit_resume_waits (provider_path,kit_id,provider_id) VALUES (?,?,?)",
            [(f"providers/p{n}.json", f"kit-{n}", f"p{n}") for n in range(others)],
        )
    fetched: list[int] = []
    rows = kit_resume._rows

    def counting(*args: object, **kwargs: object) -> list:  # type: ignore[type-arg]
        found = rows(*args, **kwargs)  # type: ignore[arg-type]
        fetched.append(len(found))
        return found

    monkeypatch.setattr(kit_resume, "_rows", counting)

    assert _pending_kit_proposal(world, KitRequirement(kit_id="base", min_version="1.0.0")) is None
    assert kit_resume.proposed_kit_proposal(world, "kit-1") == ("1.0.0", f"sha256:{1:064x}")
    # One keyed query each, at most one row, and no wait row, at either size.
    assert fetched == [0, 1]


def test_a_kit_that_requires_nothing_keeps_its_bytes_and_digest() -> None:
    manifest = KitManifest(
        kit_id="acme",
        version="1.2.3",
        owns=("acme.",),
        artifacts=[
            {"path": "contracts/acme.value/v1.json", "artifact_digest": "sha256:" + "1" * 64}
        ],
    )
    assert "requires" not in manifest.model_dump(mode="json")
    # Computed by the manifest model before ``requires`` existed (rc/0.5.0, 2141f366e).
    assert manifest.content_digest == (
        "sha256:5fac1d826fe3a2a8f7ffaab6ae6d3a97934af29be5c7db7c870faa6fd16f9e2f"
    )
    built = _base()
    assert built.manifest.requires == ()
    assert "requires" not in built.manifest.model_dump(mode="json")
    required = manifest.model_copy(
        update={"requires": (KitRequirement(kit_id="base", min_version="1.0.0"),)}
    )
    assert required.content_digest != manifest.content_digest


def test_build_refuses_a_left_out_pin_the_required_kit_does_not_hold(tmp_path: Path) -> None:
    publisher = _instance(tmp_path / "publisher", _base())
    extra = Contract.model_validate(
        {"name": "web.local-extra", "version": 1, "fields": {"n": "int{0..9}"}}
    )
    accept_tree(publisher, _contract_files(extra), name="extra")
    accept_tree(publisher, _contract_files(_row(extra)), name="row")
    with pytest.raises(RequestRefusedError) as refused:
        _build(publisher)
    assert refused.value.error_code == "cruxible.kit.requires_unresolved"
    assert "Contract:web.local-extra/v1" in str(refused.value)
    assert "kit base 1.0.0 does not hold it at the pinned digest" in str(refused.value)


def test_add_refuses_without_the_required_kit_and_accepts_beside_it(
    tmp_path: Path, dependent: KitBundle
) -> None:
    bare = _instance(tmp_path / "bare")
    with pytest.raises(RequestRefusedError) as missing:
        _add(bare, dependent)
    assert missing.value.error_code == "cruxible.kit.requires_missing"
    assert str(missing.value).endswith(
        "Kit acme 0.1.0 requires kit base 1.0.0 or later; this instance holds none. "
        "Add it first: kit add base (or the path of a local build of base 1.0.0 or later)."
    )
    # coldps-01: the repair names the kit (the bundled base kit's reference), never '<KIT>'.
    assert missing.value.repair.arguments == {"kit": "base"}  # type: ignore[attr-defined]
    # A preview refuses the same way: nothing is proposed.
    with pytest.raises(RequestRefusedError):
        service_add_kit(bare, KitAddRequest(bundle=dependent), actor_id="owner", timestamp=STAMP)

    older = _instance(tmp_path / "older", _base("0.9.0"))
    with pytest.raises(RequestRefusedError) as behind:
        _add(older, dependent)
    assert behind.value.error_code == "cruxible.kit.requires_missing"
    assert "this instance holds base 0.9.0. Upgrade it first: kit add base " in str(behind.value)

    present = _instance(tmp_path / "present", _base())
    met = (
        KitRequirementStatus(
            kit_id="base", min_version="1.0.0", installed_version="1.0.0", met=True
        ),
    )
    # The preview and the commit say which required kit is held, and at what version.
    preview = service_add_kit(
        present, KitAddRequest(bundle=dependent), actor_id="owner", timestamp=STAMP
    )
    assert preview.status == "would_propose" and preview.requires == met
    added = _add(present, dependent)
    assert added.status == "accepted" and added.requires == met
    receipt = _receipt(present, "acme")
    assert receipt.requires == dependent.manifest.requires
    assert receipt.carried == ()
    # Base's receipt, which requires nothing, records no requires field at all.
    assert b"requires" not in pretty_canonical_bytes(
        _receipt(present, "base").model_dump(mode="json")
    )


def test_add_refuses_a_left_out_pin_this_instance_does_not_hold(
    tmp_path: Path, dependent: KitBundle
) -> None:
    # Base 1.0.0 is installed, but a release of it without the pinned Contract.
    stripped = _instance(tmp_path / "stripped", _base("1.0.0", OTHER))
    with pytest.raises(RequestRefusedError) as refused:
        _add(stripped, dependent)
    assert refused.value.error_code == "cruxible.kit.requires_unresolved"
    assert str(refused.value).endswith(
        "Kit acme 0.1.0 pins Contract:web.search-result/v1 from kit base; this instance "
        "does not hold it at the pinned digest."
    )


def test_a_name_reference_to_a_required_kind_resolves_live(tmp_path: Path) -> None:
    publisher = _instance(tmp_path / "publisher", _base())
    title = _claim_type(
        "acme.page.title",
        "string",
        allowed_subject_kinds=["acme.page"],
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
            rules=(
                ClaimEvidenceAdmissionRule(
                    rule_id="captured",
                    claim_roles=("observation",),
                    capture_contracts=(KIND.identity.name,),
                    admission="direct",
                    subject_binding="exact_claim_subject",
                ),
            )
        ),
    )
    accept_tree(
        publisher,
        {
            subject_kind_path("acme.page"): render_subject_kind(
                keyed_subject_kind("acme.page", ("acme.page.url",))
            ),
            **{
                claim_type_path(t.predicate): render_claim_type(t)
                for t in (title, _key_type("acme.page.url", "acme.page"))
            },
        },
        name="vocabulary",
    )
    bundle = _build(publisher)
    assert bundle.manifest.requires == (KitRequirement(kit_id="base", min_version="1.0.0"),)
    assert not any(path.startswith("capture-contracts/") for path in bundle.contents())

    consumer = _instance(tmp_path / "consumer", _base())
    tree = consumer.tree_at(consumer.accepted_coordinate().git_oid)
    path = capture_contract_path(KIND.identity.name)
    accept_tree(consumer, {path: _retirement(path, tree[path])}, name="retire-kind")
    with pytest.raises(RequestRefusedError) as refused:
        _add(consumer, bundle)
    assert refused.value.error_code == "cruxible.kit.requires_unresolved"
    assert (
        "CaptureContract:web.page-capture from kit base; this instance does not hold it live"
        in (str(refused.value))
    )

    fresh = _instance(tmp_path / "fresh", _base())
    assert _add(fresh, bundle).status == "accepted"


def test_remove_refuses_a_required_kit_and_status_shows_requirements(
    tmp_path: Path, dependent: KitBundle
) -> None:
    consumer = _instance(tmp_path / "consumer", _base(), dependent)
    with pytest.raises(RequestRefusedError) as held:
        _remove(consumer, "base")
    assert held.value.error_code == "cruxible.kit.remove_required"
    assert str(held.value).endswith("Kit base cannot be removed: kit acme requires it.")
    assert held.value.repair.arguments == {"kit_id": "acme"}  # type: ignore[attr-defined]

    status = {kit.kit_id: kit for kit in service_kit_status(consumer).kits}
    assert set(status) == {"base", "acme"}
    assert status["base"].requires == ()
    [requirement] = status["acme"].requires
    assert requirement.model_dump() == {
        "kit_id": "base",
        "min_version": "1.0.0",
        "installed_version": "1.0.0",
        "met": True,
    }

    # Lowering base below what acme requires is refused, preview and commit alike.
    for options in ({"allow_downgrade": True}, {"allow_downgrade": True, "dry_run": False}):
        with pytest.raises(RequestRefusedError) as lowered:
            service_add_kit(
                consumer,
                KitAddRequest(bundle=_base("0.9.0"), **options),  # type: ignore[arg-type]
                actor_id="owner",
                timestamp=STAMP,
            )
        assert lowered.value.error_code == "cruxible.kit.requires_missing"
        assert str(lowered.value).endswith(
            "Kit base cannot be changed to 0.9.0: kit acme 0.1.0 requires base 1.0.0 or "
            "later. Keep base at 1.0.0 or later, or remove acme first."
        )
        assert lowered.value.repair.arguments == {"kit_id": "acme"}  # type: ignore[attr-defined]
    # An upgrade is never refused by a requirement.
    assert _add(consumer, _base("1.1.0")).status == "accepted"
    [ahead] = {kit.kit_id: kit for kit in service_kit_status(consumer).kits}["acme"].requires
    assert (ahead.installed_version, ahead.met) == ("1.1.0", True)

    assert _remove(consumer, "acme").status == "accepted"
    assert _remove(consumer, "base").status == "accepted"
    assert service_kit_status(consumer).kits == ()


def test_the_automation_template_is_checked_beside_the_required_kits(tmp_path: Path) -> None:
    publisher = _instance(tmp_path / "publisher", _base())
    accept_tree(publisher, _contract_files(_row(HIT)), name="row")
    template = {
        "kind": "change_set",
        "members": [
            {"kind": "runbook", "name": "acme.start", "steps": [{"action": "evidence.sweep"}]}
        ],
    }
    bundle = service_build_kit(
        publisher,
        KitBuildRequest(
            kit_id="acme",
            version="0.1.0",
            owns=("acme.",),
            automation_template=KitAutomationTemplate(
                path="automation.json", content=json.dumps(template)
            ),
        ),
        template_actor_id="owner",
    ).bundle
    assert bundle.manifest.requires == (KitRequirement(kit_id="base", min_version="1.0.0"),)
    assert bundle.manifest.automation_template == "automation.json"


# -- F-001: requirements are rechecked when a delayed kit change lands ---------------------


def _independent_consumer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A consumer instance under independent approval, with base 1.0.0 approved."""

    from cruxible_core.runtime.playbill_manager import get_playbill_manager
    from tests.test_server.test_playbill_kits import _fresh_open_worlds

    worlds = _fresh_open_worlds(tmp_path / "worlds", monkeypatch, independent=True)
    _publisher, world = next(worlds)
    consumer = get_playbill_manager().get(world.instance_id)
    base = _add_as_operator(consumer, _base())
    assert base.status == "proposed"
    world.approve(base.proposal_id)
    return worlds, world, consumer


def _add_as_operator(instance: PlaybillInstance, bundle: KitBundle):
    return service_add_kit(
        instance, KitAddRequest(bundle=bundle, dry_run=False), actor_id="operator", timestamp=STAMP
    )


def _remove_as_operator(instance: PlaybillInstance, kit_id: str):
    return service_remove_kit(
        instance,
        KitRemoveRequest(kit_id=kit_id, dry_run=False),
        actor_id="operator",
        timestamp=STAMP,
    )


def _approval(world, proposal_id: str):
    """The reviewer's approval of ``proposal_id``, as the HTTP surface answers it."""

    from tests.test_server.test_playbill_kits import ApprovalStatement, LocalEd25519ApprovalSigner

    path = f"/api/v1/{world.instance_id}/proposals/{proposal_id}"
    challenge = world.http.post(f"{path}/approval-challenge", json={"signer_id": "reviewer"})
    assert challenge.status_code == 200, challenge.text
    body = challenge.json()
    signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=world.reviewer_key,
        expected_public_key=body["signer_principal"]["public_key"],
        forbidden_roots=(),
    )
    attestation = signer.sign(ApprovalStatement.model_validate(body["statement"]))
    return world.http.post(
        f"{path}/approvals", json={"attestation": attestation.model_dump(mode="json")}
    )


def test_a_pending_dependent_is_refused_at_approval_once_its_required_kit_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dependent: KitBundle
) -> None:
    worlds, world, consumer = _independent_consumer(tmp_path, monkeypatch)
    try:
        pending = _add_as_operator(consumer, dependent)
        assert pending.status == "proposed"
        removal = _remove_as_operator(consumer, "base")
        assert removal.status == "proposed"
        world.approve(removal.proposal_id)

        approved = _approval(world, pending.proposal_id)
        assert approved.status_code == 400, approved.text
        assert "cruxible.kit.requires_missing" in approved.text
        assert "Kit acme 0.1.0 requires kit base 1.0.0 or later; this instance holds none." in (
            approved.text
        )
        assert service_kit_status(consumer).kits == ()
    finally:
        for _ in worlds:
            pass


def test_a_pending_removal_is_refused_at_approval_once_a_dependent_was_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dependent: KitBundle
) -> None:
    worlds, world, consumer = _independent_consumer(tmp_path, monkeypatch)
    try:
        removal = _remove_as_operator(consumer, "base")
        assert removal.status == "proposed"
        added = _add_as_operator(consumer, dependent)
        assert added.status == "proposed"
        world.approve(added.proposal_id)

        approved = _approval(world, removal.proposal_id)
        assert approved.status_code == 400, approved.text
        assert "cruxible.kit.remove_required" in approved.text
        assert "Kit base cannot be removed: kit acme requires it." in approved.text
        assert {kit.kit_id for kit in service_kit_status(consumer).kits} == {"base", "acme"}
    finally:
        for _ in worlds:
            pass


def test_a_pending_downgrade_is_refused_at_approval_once_a_dependent_needs_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dependent: KitBundle
) -> None:
    worlds, world, consumer = _independent_consumer(tmp_path, monkeypatch)
    try:
        lowered = service_add_kit(
            consumer,
            KitAddRequest(bundle=_base("0.9.0"), allow_downgrade=True, dry_run=False),
            actor_id="operator",
            timestamp=STAMP,
        )
        assert lowered.status == "proposed"
        added = _add_as_operator(consumer, dependent)
        assert added.status == "proposed"
        world.approve(added.proposal_id)

        approved = _approval(world, lowered.proposal_id)
        assert approved.status_code == 400, approved.text
        assert "cruxible.kit.requires_missing" in approved.text
        assert (
            "Kit base cannot be changed to 0.9.0: kit acme 0.1.0 requires base 1.0.0 or later. "
            "Keep base at 1.0.0 or later, or remove acme first."
        ) in approved.text
        versions = {kit.kit_id: kit.version for kit in service_kit_status(consumer).kits}
        assert versions == {"base": "1.0.0", "acme": "0.1.0"}
    finally:
        for _ in worlds:
            pass


def test_the_activation_itself_rechecks_a_recompiled_dependent(
    tmp_path: Path, dependent: KitBundle
) -> None:
    """The last gate, for a candidate that reaches activation at a head without base."""

    from cruxible_core.service.kits import refuse_unmet_kit_requires

    consumer = _instance(tmp_path / "consumer", _base(), dependent)
    tree = consumer.tree_at(consumer.accepted_coordinate().git_oid)
    assert _remove(consumer, "acme").status == "accepted"
    assert _remove(consumer, "base").status == "accepted"
    after = {
        **consumer.tree_at(consumer.accepted_coordinate().git_oid),
        "documents/kit-acme.json": tree["documents/kit-acme.json"],
    }
    with pytest.raises(RequestRefusedError) as refused:
        refuse_unmet_kit_requires(consumer, ("documents/kit-acme.json",), after)
    assert refused.value.error_code == "cruxible.kit.requires_missing"
    # A change that writes no kit receipt is not read at all.
    refuse_unmet_kit_requires(consumer, ("contracts/acme.hit-row/v1.json",), after)


# -- F-002: a key type naming a required kit's SubjectKind -----------------------------------

ITEM = "web.item"


def _item_kind() -> dict[str, bytes]:
    """SubjectKind web.item, keyed by its ClaimType web.item.slug."""

    key = _key_type(f"{ITEM}.slug", ITEM)
    return {
        claim_type_path(key.predicate): render_claim_type(key),
        subject_kind_path(ITEM): render_subject_kind(keyed_subject_kind(ITEM, (f"{ITEM}.slug",))),
    }


def _keyed_base(*, with_kind: bool = True) -> KitBundle:
    tree = _contract_files(HIT, OTHER)
    if with_kind:
        tree.update(_item_kind())
    return build_kit(tree, KitBuildRequest(kit_id="base", version="1.0.0", owns=("web.",)))


KEYED = Contract.model_validate(
    {
        "name": "acme.keyed-row",
        "version": 1,
        "fields": {"id": f"key<{ITEM}>", "slugs": f"list<key_part<{ITEM}:slug>>{{4}}"},
    }
)


def test_a_key_type_on_a_required_kind_builds_previews_and_commits(tmp_path: Path) -> None:
    publisher = _instance(tmp_path / "publisher", _keyed_base())
    accept_tree(publisher, _contract_files(KEYED), name="keyed")
    bundle = _build(publisher)
    assert bundle.manifest.requires == (KitRequirement(kit_id="base", min_version="1.0.0"),)
    assert sorted(bundle.contents()) == [contract_path("acme.keyed-row", 1)]

    consumer = _instance(tmp_path / "consumer", _keyed_base())
    before = consumer.accepted_coordinate().git_oid
    preview = service_add_kit(
        consumer, KitAddRequest(bundle=bundle), actor_id="owner", timestamp=STAMP
    )
    assert preview.status == "would_propose", preview
    assert consumer.accepted_coordinate().git_oid == before
    assert _add(consumer, bundle).status == "accepted"

    kindless = _instance(tmp_path / "kindless", _keyed_base(with_kind=False))
    for options in ({}, {"dry_run": False}):
        with pytest.raises(RequestRefusedError) as refused:
            service_add_kit(
                kindless,
                KitAddRequest(bundle=bundle, **options),  # type: ignore[arg-type]
                actor_id="owner",
                timestamp=STAMP,
            )
        assert refused.value.error_code == "cruxible.kit.requires_unresolved"
        assert f"SubjectKind:{ITEM} from kit base" in str(refused.value)


def test_a_key_type_on_a_kind_the_required_kit_does_not_hold_refuses_the_build(
    tmp_path: Path,
) -> None:
    # Base here was installed without the kind; the kind was authored locally
    # under base's prefix, so a consumer of base would not hold it.
    publisher = _instance(tmp_path / "publisher", _keyed_base(with_kind=False))
    accept_tree(publisher, _item_kind(), name="local-kind")
    accept_tree(publisher, _contract_files(KEYED), name="keyed")
    with pytest.raises(RequestRefusedError) as refused:
        _build(publisher)
    assert refused.value.error_code == "cruxible.kit.requires_unresolved"
    assert f"SubjectKind:{ITEM}, under web., which kit base owns" in str(refused.value)


# -- Cross-kit required external SubjectKind relationships vs optional references -----------


def _kind_bundle(kit_id: str, version: str, owns: str, *kinds: str) -> KitBundle:
    tree: dict[str, bytes] = {}
    for kind in kinds:
        key = _key_type(f"{kind}.slug", kind)
        tree[claim_type_path(key.predicate)] = render_claim_type(key)
        tree[subject_kind_path(kind)] = render_subject_kind(
            keyed_subject_kind(kind, (key.predicate,))
        )
    return build_kit(tree, KitBuildRequest(kit_id=kit_id, version=version, owns=(owns,)))


def _subject_ref_claim_type(
    predicate: str,
    *,
    allowed_subject_kinds: Sequence[str],
    target_kinds: Sequence[str],
    as_list: bool = False,
) -> dict[str, bytes]:
    spelling = "subject<" + " | ".join(sorted(target_kinds)) + ">"
    if as_list:
        spelling = f"list<{spelling}>{{16}}"
    ct = _claim_type(
        predicate,
        spelling,
        allowed_subject_kinds=sorted(allowed_subject_kinds),
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(),
    )
    return {claim_type_path(ct.predicate): render_claim_type(ct)}


def test_required_external_subject_kind_ref_discovers_requires_and_validates_install(
    tmp_path: Path,
) -> None:
    assurance_v1 = _kind_bundle("assurance", "1.0.0", "assurance.", "assurance.requirement")
    assurance_v2 = _kind_bundle("assurance", "2.0.0", "assurance.", "assurance.other")

    publisher = _instance(tmp_path / "publisher", assurance_v1)
    machine_key = _key_type("plant.machine.slug", "plant.machine")
    accept_tree(
        publisher,
        {
            claim_type_path(machine_key.predicate): render_claim_type(machine_key),
            subject_kind_path("plant.machine"): render_subject_kind(
                keyed_subject_kind("plant.machine", (machine_key.predicate,))
            ),
            **_subject_ref_claim_type(
                "plant.machine.governed_by",
                allowed_subject_kinds=("plant.machine",),
                target_kinds=("assurance.requirement",),
            ),
        },
        name="plant-vocab",
    )
    plant = service_build_kit(
        publisher, KitBuildRequest(kit_id="plant", version="1.0.0", owns=("plant.",))
    ).bundle

    assert plant.manifest.requires == (KitRequirement(kit_id="assurance", min_version="1.0.0"),)
    assert not any(p.startswith("subject-kinds/assurance.") for p in plant.contents())

    # Fresh host without assurance: refused in both preview and commit.
    bare = _instance(tmp_path / "bare")
    for dry_run in (True, False):
        before = bare.accepted_coordinate().git_oid
        with pytest.raises(RequestRefusedError) as missing:
            service_add_kit(
                bare,
                KitAddRequest(bundle=plant, dry_run=dry_run),
                actor_id="owner",
                timestamp=STAMP,
            )
        assert missing.value.error_code == "cruxible.kit.requires_missing"
        assert "Kit plant 1.0.0 requires kit assurance 1.0.0 or later" in str(missing.value)
        assert bare.accepted_coordinate().git_oid == before

    # Higher version of assurance that lacks assurance.requirement: refused in preview and commit.
    incompatible = _instance(tmp_path / "incompatible", assurance_v2)
    for dry_run in (True, False):
        before = incompatible.accepted_coordinate().git_oid
        with pytest.raises(RequestRefusedError) as unresolved:
            service_add_kit(
                incompatible,
                KitAddRequest(bundle=plant, dry_run=dry_run),
                actor_id="owner",
                timestamp=STAMP,
            )
        assert unresolved.value.error_code == "cruxible.kit.requires_unresolved"
        assert "SubjectKind:assurance.requirement from kit assurance" in str(unresolved.value)
        assert incompatible.accepted_coordinate().git_oid == before

    # Even a legacy bundle omitting `requires` is refused beside assurance 2.0.0.
    raw = plant.model_dump(mode="json")
    raw["manifest"].pop("requires", None)
    omitted_requires = KitBundle.model_validate(raw)
    for dry_run in (True, False):
        with pytest.raises(RequestRefusedError) as unresolved:
            service_add_kit(
                incompatible,
                KitAddRequest(bundle=omitted_requires, dry_run=dry_run),
                actor_id="owner",
                timestamp=STAMP,
            )
        assert unresolved.value.error_code == "cruxible.kit.requires_unresolved"
        assert "SubjectKind:assurance.requirement from kit assurance" in str(unresolved.value)

    # Locally retired target SubjectKind on consumer: refused in both preview and commit.
    retired_target = _instance(tmp_path / "retired", assurance_v1)
    sk_path = subject_kind_path("assurance.requirement")
    tree = retired_target.tree_at(retired_target.accepted_coordinate().git_oid)
    accept_tree(retired_target, {sk_path: _retirement(sk_path, tree[sk_path])}, name="retire-req")
    for dry_run in (True, False):
        with pytest.raises(RequestRefusedError) as unresolved:
            service_add_kit(
                retired_target,
                KitAddRequest(bundle=plant, dry_run=dry_run),
                actor_id="owner",
                timestamp=STAMP,
            )
        assert unresolved.value.error_code == "cruxible.kit.requires_unresolved"

    # Compatible consumer: preview leaves head untouched; commit lands; removal refuses before data.
    consumer = _instance(tmp_path / "consumer", assurance_v1)
    before = consumer.accepted_coordinate().git_oid
    preview = service_add_kit(
        consumer, KitAddRequest(bundle=plant, dry_run=True), actor_id="owner", timestamp=STAMP
    )
    assert preview.status == "would_propose"
    assert consumer.accepted_coordinate().git_oid == before
    assert _add(consumer, plant).status == "accepted"

    for dry_run in (True, False):
        with pytest.raises(RequestRefusedError) as held:
            service_remove_kit(
                consumer,
                KitRemoveRequest(kit_id="assurance", dry_run=dry_run),
                actor_id="owner",
                timestamp=STAMP,
            )
        assert held.value.error_code == "cruxible.kit.remove_required"
        assert "Kit assurance cannot be removed: kit plant requires it." in str(held.value)


def test_build_refuses_required_external_subject_kind_absent_from_owning_kit(
    tmp_path: Path,
) -> None:
    # assurance 2.0.0 owns assurance. but does not hold assurance.requirement.
    assurance_v2 = _kind_bundle("assurance", "2.0.0", "assurance.", "assurance.other")
    publisher = _instance(tmp_path / "publisher", assurance_v2)
    machine_key = _key_type("plant.machine.slug", "plant.machine")
    accept_tree(
        publisher,
        {
            claim_type_path(machine_key.predicate): render_claim_type(machine_key),
            subject_kind_path("plant.machine"): render_subject_kind(
                keyed_subject_kind("plant.machine", (machine_key.predicate,))
            ),
            **_subject_ref_claim_type(
                "plant.machine.governed_by",
                allowed_subject_kinds=("plant.machine",),
                target_kinds=("assurance.requirement",),
            ),
        },
        name="plant-missing-req",
    )
    with pytest.raises(RequestRefusedError) as refused:
        service_build_kit(
            publisher, KitBuildRequest(kit_id="plant", version="1.0.0", owns=("plant.",))
        )
    assert refused.value.error_code == "cruxible.kit.requires_unresolved"
    assert "SubjectKind:assurance.requirement, under assurance., which kit assurance owns" in str(
        refused.value
    )


def test_list_ref_extension_field_query_and_disjunctive_external_kinds(tmp_path: Path) -> None:
    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.query.definitions import (
        QueryBudgets,
        QueryDefinition,
        QueryEntry,
        QueryEvaluationPolicy,
        query_definition_path,
        render_query_definition,
    )

    assurance_both = _kind_bundle(
        "assurance", "1.0.0", "assurance.", "assurance.requirement", "assurance.control"
    )
    assurance_control_only = _kind_bundle("assurance", "2.0.0", "assurance.", "assurance.control")
    assurance_other_only = _kind_bundle("assurance", "3.0.0", "assurance.", "assurance.other")

    # 1. List of Ref[Requirement] + extension scalar on assurance.requirement + Query on it.
    pub = _instance(tmp_path / "pub", assurance_both)
    machine_key = _key_type("plant.machine.slug", "plant.machine")
    ext_field = _claim_type(
        "plant.requirement_tag",
        "string",
        allowed_subject_kinds=["assurance.requirement"],
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(),
    )
    query_def = QueryDefinition(
        identity=ArtifactIdentity(kind="QueryDefinition", name="plant.requirements"),
        entry=QueryEntry(binding="req", subject_kinds=("assurance.requirement",)),
        result_binding="req",
        result_shape="subject",
        result_cardinality="many",
        dedupe="subject",
        evaluation_policy=QueryEvaluationPolicy(
            visible_verdicts=("supported",),
            visible_currency=("current",),
            conflict_behavior="surface_conflicts",
        ),
        default_budgets=QueryBudgets(max_results=100, max_traversal_depth=0),
        maximum_budgets=QueryBudgets(max_results=1000, max_traversal_depth=0),
    )
    accept_tree(
        pub,
        {
            claim_type_path(machine_key.predicate): render_claim_type(machine_key),
            subject_kind_path("plant.machine"): render_subject_kind(
                keyed_subject_kind("plant.machine", (machine_key.predicate,))
            ),
            **_subject_ref_claim_type(
                "plant.machine.requirements",
                allowed_subject_kinds=("plant.machine",),
                target_kinds=("assurance.requirement",),
                as_list=True,
            ),
            claim_type_path(ext_field.predicate): render_claim_type(ext_field),
            query_definition_path("plant.requirements"): render_query_definition(query_def),
        },
        name="plant-rich",
    )
    plant_rich = service_build_kit(
        pub, KitBuildRequest(kit_id="plant", version="1.0.0", owns=("plant.",))
    ).bundle
    assert plant_rich.manifest.requires == (
        KitRequirement(kit_id="assurance", min_version="1.0.0"),
    )
    # Refused when assurance.requirement is missing.
    no_req = _instance(tmp_path / "no-req", assurance_control_only)
    with pytest.raises(RequestRefusedError) as refused:
        _add(no_req, plant_rich)
    assert refused.value.error_code == "cruxible.kit.requires_unresolved"

    # 2. Disjunctive all-external union (assurance.control | assurance.requirement):
    # satisfies when at least one arm is live, refuses only when all arms are absent.
    pub_union = _instance(tmp_path / "pub-union", assurance_both)
    accept_tree(
        pub_union,
        {
            claim_type_path(machine_key.predicate): render_claim_type(machine_key),
            subject_kind_path("plant.machine"): render_subject_kind(
                keyed_subject_kind("plant.machine", (machine_key.predicate,))
            ),
            **_subject_ref_claim_type(
                "plant.machine.governed_by",
                allowed_subject_kinds=("plant.machine",),
                target_kinds=("assurance.control", "assurance.requirement"),
            ),
        },
        name="plant-union",
    )
    plant_union = service_build_kit(
        pub_union, KitBuildRequest(kit_id="plant", version="1.0.0", owns=("plant.",))
    ).bundle
    assert plant_union.manifest.requires == (
        KitRequirement(kit_id="assurance", min_version="1.0.0"),
    )
    # Both alternatives have one owner. Its upgrade may retire one, and
    # removal of that sole owner still fails the manifest requirement.
    with_both = _instance(tmp_path / "with-both", assurance_both, plant_union)
    upgraded = _add(with_both, assurance_control_only)
    assert upgraded.status == "accepted"
    actions = {item.identity: item.action for item in upgraded.plan}
    assert actions["SubjectKind:assurance.requirement"] == "retire"
    with pytest.raises(RequestRefusedError) as required:
        _remove(with_both, "assurance")
    assert required.value.error_code == "cruxible.kit.remove_required"
    with_control = _instance(tmp_path / "with-control", assurance_control_only)
    assert _add(with_control, plant_union).status == "accepted"
    with_neither = _instance(tmp_path / "with-neither", assurance_other_only)
    with pytest.raises(RequestRefusedError) as refused:
        _add(with_neither, plant_union)
    assert refused.value.error_code == "cruxible.kit.requires_unresolved"


def test_intentional_optional_references_do_not_force_requires_or_block_install(
    tmp_path: Path,
) -> None:
    assurance_v1 = _kind_bundle("assurance", "1.0.0", "assurance.", "assurance.requirement")
    assurance_v2 = _kind_bundle("assurance", "2.0.0", "assurance.", "assurance.other")

    publisher = _instance(tmp_path / "publisher", assurance_v1)
    machine_key = _key_type("plant.machine.slug", "plant.machine")
    shared_tag = _claim_type(
        "plant.tag",
        "string",
        allowed_subject_kinds=["assurance.requirement", "plant.machine"],
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(),
    )
    opt_contract = Contract.model_validate(
        {
            "name": "plant.note-row",
            "version": 1,
            "fields": {
                "machine": "subject<plant.machine>",
                "optional_req": {
                    "type": {"kind": "subject", "subject_kinds": ["assurance.requirement"]},
                    "optional": True,
                },
            },
        }
    )
    accept_tree(
        publisher,
        {
            claim_type_path(machine_key.predicate): render_claim_type(machine_key),
            subject_kind_path("plant.machine"): render_subject_kind(
                keyed_subject_kind("plant.machine", (machine_key.predicate,))
            ),
            # Polymorphic union including local plant.machine: assurance.requirement is optional.
            **_subject_ref_claim_type(
                "plant.machine.related",
                allowed_subject_kinds=("plant.machine",),
                target_kinds=("plant.machine", "assurance.requirement"),
            ),
            # Unowned external reference (no kit owns custom.): remains standalone/optional.
            **_subject_ref_claim_type(
                "plant.machine.external_ticket",
                allowed_subject_kinds=("plant.machine",),
                target_kinds=("custom.ticket",),
            ),
            # Built-in reserved descriptor kind: never requires a SubjectKind artifact.
            **_subject_ref_claim_type(
                "plant.machine.descriptor",
                allowed_subject_kinds=("plant.machine",),
                target_kinds=("semantic.subject",),
            ),
            claim_type_path(shared_tag.predicate): render_claim_type(shared_tag),
            **_contract_files(opt_contract),
        },
        name="plant-optional",
    )
    plant = service_build_kit(
        publisher, KitBuildRequest(kit_id="plant", version="1.0.0", owns=("plant.",))
    ).bundle

    # No required dependency added; manifest bytes omit `requires`.
    assert plant.manifest.requires == ()
    assert "requires" not in plant.manifest.model_dump(mode="json")

    # Installs cleanly alone (no assurance), and beside assurance 2.0.0 (without requirement).
    bare = _instance(tmp_path / "bare")
    assert _add(bare, plant).status == "accepted"

    beside_v2 = _instance(tmp_path / "beside-v2", assurance_v2)
    assert _add(beside_v2, plant).status == "accepted"

    # With assurance 1.0.0 installed, assurance can still be removed: plant does not require it.
    beside_v1 = _instance(tmp_path / "beside-v1", assurance_v1)
    assert _add(beside_v1, plant).status == "accepted"
    assert _remove(beside_v1, "assurance").status == "accepted"


def _assurance_with_statement(version: str, *, include_severity: bool = False) -> KitBundle:
    req_key = _key_type("assurance.requirement.slug", "assurance.requirement")
    stmt = _claim_type(
        "assurance.requirement.statement",
        "string",
        allowed_subject_kinds=["assurance.requirement"],
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(),
    )
    tree: dict[str, bytes] = {
        claim_type_path(req_key.predicate): render_claim_type(req_key),
        claim_type_path(stmt.predicate): render_claim_type(stmt),
        subject_kind_path("assurance.requirement"): render_subject_kind(
            keyed_subject_kind("assurance.requirement", (req_key.predicate,))
        ),
    }
    if include_severity:
        sev = _claim_type(
            "assurance.requirement.severity",
            "string",
            allowed_subject_kinds=["assurance.requirement"],
            evidence_admission_policy=ClaimEvidenceAdmissionPolicy(),
        )
        tree[claim_type_path(sev.predicate)] = render_claim_type(sev)
    return build_kit(
        tree, KitBuildRequest(kit_id="assurance", version=version, owns=("assurance.",))
    )


def _plant_requiring_assurance(tmp_path: Path, assurance_v1: KitBundle) -> KitBundle:
    pub = _instance(tmp_path / "plant-pub", assurance_v1)
    machine_key = _key_type("plant.machine.slug", "plant.machine")
    accept_tree(
        pub,
        {
            claim_type_path(machine_key.predicate): render_claim_type(machine_key),
            subject_kind_path("plant.machine"): render_subject_kind(
                keyed_subject_kind("plant.machine", (machine_key.predicate,))
            ),
            **_subject_ref_claim_type(
                "plant.machine.governed_by",
                allowed_subject_kinds=("plant.machine",),
                target_kinds=("assurance.requirement",),
            ),
        },
        name="plant-vocab",
    )
    return service_build_kit(
        pub, KitBuildRequest(kit_id="plant", version="1.0.0", owns=("plant.",))
    ).bundle


def test_upgrade_dropping_required_subject_kind_preserves_kind_and_key_for_dependent_kit(
    tmp_path: Path,
) -> None:
    from cruxible_client.contracts.claim_types import parse_claim_type
    from cruxible_client.contracts.subject_kinds import parse_subject_kind

    assurance_v1 = _assurance_with_statement("1.0.0")
    assurance_v11 = _assurance_with_statement("1.1.0", include_severity=True)
    assurance_v2 = _kind_bundle("assurance", "2.0.0", "assurance.", "assurance.other")
    plant = _plant_requiring_assurance(tmp_path, assurance_v1)

    consumer = _instance(tmp_path / "consumer", assurance_v1, plant)
    # Additive upgrade leaves assurance.requirement unchanged.
    assert _add(consumer, assurance_v11).status == "accepted"

    # Preview and commit parity on breaking 2.0.0 upgrade: assurance.requirement
    # and its key ClaimType are preserved live; unused statement/severity retire.
    before = consumer.accepted_coordinate().git_oid
    preview = service_add_kit(
        consumer,
        KitAddRequest(bundle=assurance_v2, dry_run=True),
        actor_id="owner",
        timestamp=STAMP,
    )
    assert preview.status == "would_propose", preview
    assert consumer.accepted_coordinate().git_oid == before
    preview_actions = {item.path: (item.action, item.dependent_count) for item in preview.plan}
    assert preview_actions[subject_kind_path("assurance.requirement")] == ("keep", 1)
    assert preview_actions[claim_type_path("assurance.requirement.slug")] == ("keep", 1)
    assert preview_actions[claim_type_path("assurance.requirement.statement")] == ("retire", 0)
    assert preview_actions[subject_kind_path("assurance.other")] == ("add", 0)

    committed = _add(consumer, assurance_v2)
    assert committed.status == "accepted", committed
    assert {item.path: (item.action, item.dependent_count) for item in committed.plan} == (
        preview_actions
    )
    tree = consumer.tree_at(consumer.accepted_coordinate().git_oid)
    assert (
        parse_subject_kind(
            tree[subject_kind_path("assurance.requirement")],
            path=subject_kind_path("assurance.requirement"),
        ).lifecycle.state
        == "live"
    )
    assert (
        parse_claim_type(
            tree[claim_type_path("assurance.requirement.slug")],
            path=claim_type_path("assurance.requirement.slug"),
        ).lifecycle.state
        == "live"
    )
    assert (
        parse_claim_type(
            tree[claim_type_path("assurance.requirement.statement")],
            path=claim_type_path("assurance.requirement.statement"),
        ).lifecycle.state
        == "retired"
    )
    # Retained in assurance's receipt so status and idempotency stay clean.
    receipt = _receipt(consumer, "assurance")
    retained_paths = {item.path for item in receipt.artifacts}
    assert subject_kind_path("assurance.requirement") in retained_paths
    assert claim_type_path("assurance.requirement.slug") in retained_paths
    assert _add(consumer, assurance_v2).status == "unchanged"

    # Forced retire_dependents targeting either the preserved SubjectKind or its key
    # ClaimType is refused in both preview and commit while plant is installed.
    for target in (
        "SubjectKind:assurance.requirement",
        "ClaimType:assurance.requirement.slug",
    ):
        for dry_run in (True, False):
            with pytest.raises(RequestRefusedError) as refused:
                service_add_kit(
                    consumer,
                    KitAddRequest(
                        bundle=assurance_v2,
                        retire_dependents=(target,),
                        dry_run=dry_run,
                    ),
                    actor_id="owner",
                    timestamp=STAMP,
                )
            assert refused.value.error_code == "cruxible.kit.requires_unresolved"
            assert "kit plant 1.0.0 requires live" in str(refused.value)
            assert refused.value.repair.arguments == {"kit_id": "plant"}  # type: ignore[attr-defined]

    # Once plant is removed, retiring the previously kept SubjectKind succeeds cleanly.
    assert _remove(consumer, "plant").status == "accepted"
    retired = _add(
        consumer,
        assurance_v2,
        retire_dependents=(
            "ClaimType:assurance.requirement.slug",
            "SubjectKind:assurance.requirement",
        ),
    )
    assert retired.status == "accepted", retired
    after_tree = consumer.tree_at(consumer.accepted_coordinate().git_oid)
    assert (
        parse_subject_kind(
            after_tree[subject_kind_path("assurance.requirement")],
            path=subject_kind_path("assurance.requirement"),
        ).lifecycle.state
        == "retired"
    )


@pytest.mark.parametrize("field", ["subject<web.item>", "key<web.item>"])
def test_retained_kit_contract_protects_its_own_kind_and_key(tmp_path: Path, field: str) -> None:
    row = Contract.model_validate({"name": "web.row", "version": 1, "fields": {"item": field}})
    files = {**_item_kind(), **_contract_files(row)}
    original = build_kit(files, KitBuildRequest(kit_id="web", version="1.0.0", owns=("web.",)))
    replacement = _kind_bundle("web", "2.0.0", "web.", "web.other")
    host = _instance(tmp_path / "host", original)
    kind, key, contract = "SubjectKind:web.item", "ClaimType:web.item.slug", "Contract:web.row/v1"

    def check_blocked() -> None:
        before = host.accepted_coordinate()
        for dry_run in (True, False):
            result = service_remove_kit(
                host,
                KitRemoveRequest(kit_id="web", dry_run=dry_run),
                actor_id="owner",
                timestamp=STAMP,
            )
            assert result.status == ("would_block" if dry_run else "blocked")
            assert result.detail and kind in result.detail and contract in result.detail
            assert "keep" in result.detail
            for target in (kind, key):
                with pytest.raises(RequestRefusedError) as refused:
                    service_add_kit(
                        host,
                        KitAddRequest(
                            bundle=replacement, retire_dependents=(target,), dry_run=dry_run
                        ),
                        actor_id="owner",
                        timestamp=STAMP,
                    )
                assert refused.value.error_code == "cruxible.kit.requires_unresolved"
                assert target in str(refused.value) and contract in str(refused.value)
                assert kind in str(refused.value)
                repair = refused.value.repair
                assert isinstance(repair, HandEditRepair)
                assert f"Drop {target} from retire_dependents" in repair.hand_edit.required_change
        assert host.accepted_coordinate() == before

    check_blocked()
    for dry_run in (True, False):
        result = service_add_kit(
            host,
            KitAddRequest(bundle=replacement, dry_run=dry_run),
            actor_id="owner",
            timestamp=STAMP,
        )
        assert result.status == ("would_propose" if dry_run else "accepted")
        plan = {item.identity: item for item in result.plan}
        assert all(plan[name].action == "keep" for name in (contract, kind, key))
        assert plan[kind].dependent_count == plan[key].dependent_count == 1
        assert contract in (plan[kind].detail or "")
        assert kind in (plan[key].detail or "")
    tree = host.tree_at(host.accepted_coordinate().git_oid)
    assert {path: tree[path] for path in files} == files
    assert files.keys() <= {entry.path for entry in _receipt(host, "web").artifacts}
    # A repeated upgrade sees the retained paths on the new receipt.
    check_blocked()


def test_retained_optional_contract_does_not_prevent_kind_retirement(tmp_path: Path) -> None:
    row = Contract.model_validate(
        {
            "name": "web.row",
            "version": 1,
            "fields": {"item": {"type": "subject<web.item>", "optional": True}},
        }
    )
    original = build_kit(
        {**_item_kind(), **_contract_files(row)},
        KitBuildRequest(kit_id="web", version="1.0.0", owns=("web.",)),
    )
    replacement = _kind_bundle("web", "2.0.0", "web.", "web.other")
    for result in (
        _remove(_instance(tmp_path / "remove", original), "web"),
        _add(_instance(tmp_path / "upgrade", original), replacement),
    ):
        assert result.status == "accepted"
        actions = {item.identity: item.action for item in result.plan}
        assert actions["Contract:web.row/v1"] == "keep"
        assert actions["SubjectKind:web.item"] == actions["ClaimType:web.item.slug"] == "retire"


def test_explicitly_kept_field_preserves_its_dropped_kind_and_key(tmp_path: Path) -> None:
    host = _instance(tmp_path / "host", _assurance_with_statement("1.0.0"))
    replacement = _kind_bundle("assurance", "2.0.0", "assurance.", "assurance.other")
    result = _add(host, replacement, keep=("ClaimType:assurance.requirement.statement",))
    assert result.status == "accepted"
    actions = {item.identity: item.action for item in result.plan}
    assert actions["ClaimType:assurance.requirement.statement"] == "keep"
    assert actions["SubjectKind:assurance.requirement"] == "keep"
    assert actions["ClaimType:assurance.requirement.slug"] == "keep"


def test_upgrade_and_removal_protect_local_consumers_and_allow_explicit_retirement(
    tmp_path: Path,
) -> None:
    from cruxible_client.contracts.claim_types import parse_claim_type
    from cruxible_client.contracts.subject_kinds import parse_subject_kind

    assurance_v1 = _assurance_with_statement("1.0.0")
    assurance_v2 = _kind_bundle("assurance", "2.0.0", "assurance.", "assurance.other")

    # 1. Consumer-authored local ClaimType referencing assurance.requirement.
    consumer = _instance(tmp_path / "local-ct", assurance_v1)
    local_key = _key_type("local.machine.slug", "local.machine")
    accept_tree(
        consumer,
        {
            claim_type_path(local_key.predicate): render_claim_type(local_key),
            subject_kind_path("local.machine"): render_subject_kind(
                keyed_subject_kind("local.machine", (local_key.predicate,))
            ),
            **_subject_ref_claim_type(
                "local.machine.governed_by",
                allowed_subject_kinds=("local.machine",),
                target_kinds=("assurance.requirement",),
            ),
        },
        name="local-consumer",
    )

    # Removal blocks in both preview and commit naming the live local ClaimType.
    for dry_run, expected_status in ((True, "would_block"), (False, "blocked")):
        res = service_remove_kit(
            consumer,
            KitRemoveRequest(kit_id="assurance", dry_run=dry_run),
            actor_id="owner",
            timestamp=STAMP,
        )
        assert res.status == expected_status
        assert "ClaimType:local.machine.governed_by" in (res.detail or "")

    # Default upgrade preserves assurance.requirement and its key ClaimType.
    default_up = _add(consumer, assurance_v2)
    assert default_up.status == "accepted"
    tree = consumer.tree_at(consumer.accepted_coordinate().git_oid)
    assert (
        parse_subject_kind(
            tree[subject_kind_path("assurance.requirement")],
            path=subject_kind_path("assurance.requirement"),
        ).lifecycle.state
        == "live"
    )

    # Explicit retire_dependents retires the SubjectKind, its key, and the local consumer.
    forced = _add(
        consumer,
        assurance_v2,
        retire_dependents=(
            "ClaimType:assurance.requirement.slug",
            "SubjectKind:assurance.requirement",
        ),
    )
    assert forced.status == "accepted", forced
    after = consumer.tree_at(consumer.accepted_coordinate().git_oid)
    assert (
        parse_subject_kind(
            after[subject_kind_path("assurance.requirement")],
            path=subject_kind_path("assurance.requirement"),
        ).lifecycle.state
        == "retired"
    )
    assert (
        parse_claim_type(
            after[claim_type_path("local.machine.governed_by")],
            path=claim_type_path("local.machine.governed_by"),
        ).lifecycle.state
        == "retired"
    )

    # 2. Local immutable Contract with key<assurance.requirement>: preserved on upgrade,
    # and retire_dependents refuses cleanly because Contracts are immutable.
    contract_host = _instance(tmp_path / "local-contract", assurance_v1)
    key_contract = Contract.model_validate(
        {
            "name": "local.req-row",
            "version": 1,
            "fields": {"req": "key<assurance.requirement>"},
        }
    )
    accept_tree(contract_host, _contract_files(key_contract), name="local-contract")
    preserved = _add(contract_host, assurance_v2)
    assert preserved.status == "accepted"
    assert {item.path: item.action for item in preserved.plan}[
        subject_kind_path("assurance.requirement")
    ] == "keep"
    with pytest.raises(RequestRefusedError) as refused:
        _add(contract_host, assurance_v2, retire_dependents=("SubjectKind:assurance.requirement",))
    assert refused.value.error_code == "cruxible.kit.requires_unresolved"
    assert "Contract:local.req-row/v1" in str(refused.value)


def test_optional_union_does_not_preserve_dropped_external_subject_kind_and_legacy_remove_blocks(
    tmp_path: Path,
) -> None:
    from cruxible_client.contracts.subject_kinds import parse_subject_kind

    assurance_v1 = _assurance_with_statement("1.0.0")
    assurance_v2 = _kind_bundle("assurance", "2.0.0", "assurance.", "assurance.other")

    # Optional union: assurance 2.0.0 retires assurance.requirement cleanly.
    pub = _instance(tmp_path / "opt-pub", assurance_v1)
    machine_key = _key_type("plant.machine.slug", "plant.machine")
    accept_tree(
        pub,
        {
            claim_type_path(machine_key.predicate): render_claim_type(machine_key),
            subject_kind_path("plant.machine"): render_subject_kind(
                keyed_subject_kind("plant.machine", (machine_key.predicate,))
            ),
            **_subject_ref_claim_type(
                "plant.machine.related",
                allowed_subject_kinds=("plant.machine",),
                target_kinds=("assurance.requirement", "plant.machine"),
            ),
        },
        name="opt-plant",
    )
    plant_opt = service_build_kit(
        pub, KitBuildRequest(kit_id="plant", version="1.0.0", owns=("plant.",))
    ).bundle
    assert plant_opt.manifest.requires == ()

    opt_host = _instance(tmp_path / "opt-host", assurance_v1, plant_opt)
    upgraded = _add(opt_host, assurance_v2)
    assert upgraded.status == "accepted"
    tree = opt_host.tree_at(opt_host.accepted_coordinate().git_oid)
    assert (
        parse_subject_kind(
            tree[subject_kind_path("assurance.requirement")],
            path=subject_kind_path("assurance.requirement"),
        ).lifecycle.state
        == "retired"
    )

    # Legacy required bundle with `requires` stripped: kit remove assurance STILL refuses.
    plant_req = _plant_requiring_assurance(tmp_path, assurance_v1)
    raw = plant_req.model_dump(mode="json")
    raw["manifest"].pop("requires", None)
    legacy_plant = KitBundle.model_validate(raw)
    legacy_host = _instance(tmp_path / "legacy-host", assurance_v1, legacy_plant)
    for dry_run in (True, False):
        with pytest.raises(RequestRefusedError) as held:
            service_remove_kit(
                legacy_host,
                KitRemoveRequest(kit_id="assurance", dry_run=dry_run),
                actor_id="owner",
                timestamp=STAMP,
            )
        assert held.value.error_code == "cruxible.kit.remove_required"
        assert "kit plant requires it" in str(held.value)


def test_delayed_approval_races_recheck_required_subject_kinds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under independent approval, neither a delayed dependent add nor a delayed
    breaking upgrade may land once the other makes a required SubjectKind absent."""

    from cruxible_core.runtime.playbill_manager import get_playbill_manager
    from tests.test_server.test_playbill_kits import _fresh_open_worlds

    assurance_v1 = _assurance_with_statement("1.0.0")
    assurance_v2 = _kind_bundle("assurance", "2.0.0", "assurance.", "assurance.other")
    plant = _plant_requiring_assurance(tmp_path, assurance_v1)

    # Race A: plant proposed against assurance 1.0.0; assurance 2.0.0 lands first
    # (retiring assurance.requirement); approving pending plant must refuse.
    worlds_a = _fresh_open_worlds(tmp_path / "race-a", monkeypatch, independent=True)
    _pub_a, world_a = next(worlds_a)
    try:
        consumer_a = get_playbill_manager().get(world_a.instance_id)
        p_v1 = _add_as_operator(consumer_a, assurance_v1)
        assert p_v1.status == "proposed" and p_v1.proposal_id is not None
        world_a.approve(p_v1.proposal_id)

        p_plant = _add_as_operator(consumer_a, plant)
        assert p_plant.status == "proposed" and p_plant.proposal_id is not None
        p_v2 = _add_as_operator(consumer_a, assurance_v2)
        assert p_v2.status == "proposed" and p_v2.proposal_id is not None
        world_a.approve(p_v2.proposal_id)

        approved = _approval(world_a, p_plant.proposal_id)
        assert approved.status_code == 400, approved.text
        assert "cruxible.kit.requires_unresolved" in approved.text
        assert "SubjectKind:assurance.requirement" in approved.text
        assert {kit.kit_id: kit.version for kit in service_kit_status(consumer_a).kits} == {
            "assurance": "2.0.0"
        }
    finally:
        for _ in worlds_a:
            pass

    # Race B: assurance 2.0.0 proposed first (retiring assurance.requirement while
    # no dependent exists); plant 1.0.0 lands next; approving pending assurance 2.0.0
    # must refuse rather than retiring assurance.requirement under installed plant.
    worlds_b = _fresh_open_worlds(tmp_path / "race-b", monkeypatch, independent=True)
    _pub_b, world_b = next(worlds_b)
    try:
        consumer_b = get_playbill_manager().get(world_b.instance_id)
        p_v1 = _add_as_operator(consumer_b, assurance_v1)
        assert p_v1.status == "proposed" and p_v1.proposal_id is not None
        world_b.approve(p_v1.proposal_id)

        p_v2 = _add_as_operator(consumer_b, assurance_v2)
        assert p_v2.status == "proposed" and p_v2.proposal_id is not None
        p_plant = _add_as_operator(consumer_b, plant)
        assert p_plant.status == "proposed" and p_plant.proposal_id is not None
        world_b.approve(p_plant.proposal_id)

        approved = _approval(world_b, p_v2.proposal_id)
        assert approved.status_code == 400, approved.text
        assert "cruxible.kit.requires_unresolved" in approved.text
        assert "SubjectKind:assurance.requirement" in approved.text
        assert {kit.kit_id: kit.version for kit in service_kit_status(consumer_b).kits} == {
            "assurance": "1.0.0",
            "plant": "1.0.0",
        }
    finally:
        for _ in worlds_b:
            pass


def test_upgrade_transitively_preserves_pair_kind_and_its_external_end(tmp_path: Path) -> None:
    from cruxible_client.contracts.subject_kinds import parse_subject_kind

    req_key = _key_type("assurance.requirement.slug", "assurance.requirement")
    pair_end_req = _claim_type(
        "assurance.binding.requirement",
        "subject<assurance.requirement>",
        allowed_subject_kinds=["assurance.binding"],
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(),
    )
    pair_label = _key_type("assurance.binding.label", "assurance.binding")
    assurance_v1 = build_kit(
        {
            claim_type_path(req_key.predicate): render_claim_type(req_key),
            subject_kind_path("assurance.requirement"): render_subject_kind(
                keyed_subject_kind("assurance.requirement", (req_key.predicate,))
            ),
            claim_type_path(pair_end_req.predicate): render_claim_type(pair_end_req),
            claim_type_path(pair_label.predicate): render_claim_type(pair_label),
            subject_kind_path("assurance.binding"): render_subject_kind(
                keyed_subject_kind(
                    "assurance.binding", (pair_end_req.predicate, pair_label.predicate)
                )
            ),
        },
        KitBuildRequest(kit_id="assurance", version="1.0.0", owns=("assurance.",)),
    )
    assurance_v2 = _kind_bundle("assurance", "2.0.0", "assurance.", "assurance.other")

    pub = _instance(tmp_path / "pub", assurance_v1)
    machine_key = _key_type("plant.machine.slug", "plant.machine")
    accept_tree(
        pub,
        {
            claim_type_path(machine_key.predicate): render_claim_type(machine_key),
            subject_kind_path("plant.machine"): render_subject_kind(
                keyed_subject_kind("plant.machine", (machine_key.predicate,))
            ),
            **_subject_ref_claim_type(
                "plant.machine.binding",
                allowed_subject_kinds=("plant.machine",),
                target_kinds=("assurance.binding",),
            ),
        },
        name="plant-pair-dep",
    )
    plant = service_build_kit(
        pub, KitBuildRequest(kit_id="plant", version="1.0.0", owns=("plant.",))
    ).bundle
    assert plant.manifest.requires == (KitRequirement(kit_id="assurance", min_version="1.0.0"),)

    consumer = _instance(tmp_path / "consumer", assurance_v1, plant)
    upgraded = _add(consumer, assurance_v2)
    assert upgraded.status == "accepted", upgraded
    tree = consumer.tree_at(consumer.accepted_coordinate().git_oid)
    for kind in ("assurance.binding", "assurance.requirement"):
        sk_path = subject_kind_path(kind)
        assert parse_subject_kind(tree[sk_path], path=sk_path).lifecycle.state == "live"

    # With the consumer gone, the frozen endpoint survives removal without
    # forcing the pair or its target to stay live (R13).
    assert _remove(consumer, "plant").status == "accepted"
    removed = _remove(consumer, "assurance")
    assert removed.status == "accepted"
    actions = {item.identity: item.action for item in removed.plan}
    assert actions["ClaimType:assurance.binding.requirement"] == "keep"
    assert actions["SubjectKind:assurance.binding"] == "retire"
    assert actions["SubjectKind:assurance.requirement"] == "retire"


def test_sequential_kit_changes_cannot_retire_last_live_kind_for_retained_contract(
    tmp_path: Path,
) -> None:
    """Lifecycle checks decide by arms live after the change, not by kit prefix."""
    from cruxible_client.contracts.subject_kinds import parse_subject_kind

    outside_v1 = _kind_bundle("outside", "1.0.0", "outside.", "outside.item")
    outside_v2 = _kind_bundle("outside", "2.0.0", "outside.", "outside.other")
    row = Contract.model_validate(
        {"name": "web.row", "version": 1, "fields": {"item": "subject<outside.item | web.item>"}}
    )
    pub = _instance(tmp_path / "pub", outside_v1)
    accept_tree(pub, {**_item_kind(), **_contract_files(row)}, name="web-union-contract")
    web_v1 = service_build_kit(
        pub, KitBuildRequest(kit_id="web", version="1.0.0", owns=("web.",))
    ).bundle
    # Build/install manifest policy is unchanged: owned union arm does not force requires.
    assert web_v1.manifest.requires == ()
    web_v2 = _kind_bundle("web", "2.0.0", "web.", "web.other")

    # Order 1: upgrade web dropping web.item (outside.item stays live), then try to remove outside.
    host1 = _instance(tmp_path / "order1", outside_v1, web_v1)
    upgraded_web = _add(host1, web_v2)
    assert upgraded_web.status == "accepted"
    up_actions = {item.identity: item.action for item in upgraded_web.plan}
    assert up_actions["Contract:web.row/v1"] == "keep"
    assert up_actions["SubjectKind:web.item"] == "retire"

    for dry_run in (True, False):
        with pytest.raises(RequestRefusedError) as refused:
            service_remove_kit(
                host1,
                KitRemoveRequest(kit_id="outside", dry_run=dry_run),
                actor_id="owner",
                timestamp=STAMP,
            )
        assert refused.value.error_code == "cruxible.kit.remove_required"

    # Upgrading outside to drop outside.item keeps it live and refuses forced retirement.
    upgraded_out = _add(host1, outside_v2)
    assert upgraded_out.status == "accepted"
    assert {item.identity: item.action for item in upgraded_out.plan}[
        "SubjectKind:outside.item"
    ] == "keep"
    with pytest.raises(RequestRefusedError) as forced_out:
        _add(host1, outside_v2, retire_dependents=("SubjectKind:outside.item",))
    assert forced_out.value.error_code == "cruxible.kit.requires_unresolved"
    tree1 = host1.tree_at(host1.accepted_coordinate().git_oid)
    assert (
        parse_subject_kind(
            tree1[subject_kind_path("outside.item")], path=subject_kind_path("outside.item")
        ).lifecycle.state
        == "live"
    )

    # Order 1b: remove web while outside.item is live (Contract:web.row/v1 stays retained),
    # then removing outside must block on the retained immutable Contract.
    host1b = _instance(tmp_path / "order1b", outside_v1, web_v1)
    removed_web = _remove(host1b, "web")
    assert removed_web.status == "accepted"
    assert {item.identity: item.action for item in removed_web.plan}["SubjectKind:web.item"] == (
        "retire"
    )
    for dry_run, expected_status in ((True, "would_block"), (False, "blocked")):
        blocked = service_remove_kit(
            host1b,
            KitRemoveRequest(kit_id="outside", dry_run=dry_run),
            actor_id="owner",
            timestamp=STAMP,
        )
        assert blocked.status == expected_status
        assert blocked.detail and "Contract:web.row/v1" in blocked.detail

    # Order 2: remove outside first (allowed because web.item is live), then upgrade/remove web.
    host2 = _instance(tmp_path / "order2", outside_v1, web_v1)
    removed_out = _remove(host2, "outside")
    assert removed_out.status == "accepted"
    assert {item.identity: item.action for item in removed_out.plan}[
        "SubjectKind:outside.item"
    ] == "retire"

    # Now web.item is the last live arm: upgrade must keep it and refuse forced retirement.
    upgraded_web2 = _add(host2, web_v2)
    assert upgraded_web2.status == "accepted"
    up2_actions = {item.identity: item.action for item in upgraded_web2.plan}
    assert up2_actions["Contract:web.row/v1"] == "keep"
    assert up2_actions["SubjectKind:web.item"] == "keep"
    with pytest.raises(RequestRefusedError) as forced_web:
        _add(host2, web_v2, retire_dependents=("SubjectKind:web.item",))
    assert forced_web.value.error_code == "cruxible.kit.requires_unresolved"
    assert "Contract:web.row/v1" in str(forced_web.value)
    for dry_run, expected_status in ((True, "would_block"), (False, "blocked")):
        blocked_web = service_remove_kit(
            host2,
            KitRemoveRequest(kit_id="web", dry_run=dry_run),
            actor_id="owner",
            timestamp=STAMP,
        )
        assert blocked_web.status == expected_status
        assert blocked_web.detail and "Contract:web.row/v1" in blocked_web.detail


def _minted_bundle(kit_id: str, version: str, kind: str, *contracts: Contract) -> KitBundle:
    tree = {subject_kind_path(kind): render_subject_kind(minted_subject_kind(kind))}
    tree.update(_contract_files(*contracts))
    return build_kit(tree, KitBuildRequest(kit_id=kit_id, version=version, owns=(f"{kit_id}.",)))


@pytest.mark.parametrize("change", ["remove", "upgrade"])
@pytest.mark.parametrize("first", ["outside", "shop"])
def test_delayed_kit_changes_cannot_together_retire_every_kind_a_contract_needs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, first: str
) -> None:
    """Two kit changes judged at one base, approved in turn: the second is remade at the head.

    Minted kinds carry no ClaimType, so nothing else makes the second one stale.
    """
    from cruxible_client.contracts.subject_kinds import parse_subject_kind

    row = Contract.model_validate(
        {"name": "shop.row", "version": 1, "fields": {"item": "subject<outside.item | shop.item>"}}
    )
    worlds, world, consumer = _independent_consumer(tmp_path, monkeypatch)
    try:
        for bundle in (
            _minted_bundle("outside", "1.0.0", "outside.item"),
            _minted_bundle("shop", "1.0.0", "shop.item", row),
        ):
            assert bundle.manifest.requires == ()
            added = _add_as_operator(consumer, bundle)
            assert added.status == "proposed", added.detail
            world.approve(added.proposal_id)

        def propose(kit_id: str):
            if change == "remove":
                return _remove_as_operator(consumer, kit_id)
            return _add_as_operator(consumer, _minted_bundle(kit_id, "2.0.0", f"{kit_id}.other"))

        second = "shop" if first == "outside" else "outside"
        pending = {kit_id: propose(kit_id) for kit_id in (first, second)}
        for result in pending.values():
            assert result.status == "proposed"
            assert any(
                item.action == "retire" and item.identity.startswith("SubjectKind:")
                for item in result.plan
            )
        world.approve(pending[first].proposal_id)
        head = consumer.accepted_coordinate().git_oid

        path = f"/api/v1/{world.instance_id}/proposals/{pending[second].proposal_id}"
        challenge = world.http.post(f"{path}/approval-challenge", json={"signer_id": "reviewer"})
        refused = (
            challenge
            if challenge.status_code != 200
            else _approval(world, pending[second].proposal_id)
        )
        assert refused.status_code >= 400, refused.text
        assert "requires_resubmission" in refused.text
        assert consumer.accepted_coordinate().git_oid == head

        tree = consumer.tree_at(head)
        live = {
            kind: parse_subject_kind(
                tree[subject_kind_path(kind)], path=subject_kind_path(kind)
            ).lifecycle.state
            for kind in ("outside.item", "shop.item")
        }
        assert live == {f"{first}.item": "retired", f"{second}.item": "live"}
    finally:
        for _ in worlds:
            pass
