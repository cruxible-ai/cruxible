"""Kits: export owned definitions as a release, import it as one governed change set."""

from __future__ import annotations

import base64
import json
import typing
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from cruxible_client import Cruxible
from cruxible_client.contracts.artifacts import (
    ArtifactIdentity,
    ArtifactLifecycle,
    ArtifactPin,
    ArtifactRef,
)
from cruxible_client.contracts.attestations import ApprovalStatement
from cruxible_client.contracts.authoring.inputs import (
    CaptureContractInput,
    ClaimTypeInput,
    ClaimTypeSuccessionInput,
    QueryDefinitionInput,
    SubjectInput,
    SubjectKindInput,
)
from cruxible_client.contracts.authoring.models import ClaimTypeSuccessionDependent
from cruxible_client.contracts.captures import (
    CaptureContract,
    capture_contract_digest,
    parse_capture_contract,
    render_capture_contract,
)
from cruxible_client.contracts.claim_types import ClaimType, claim_type_digest, parse_claim_type
from cruxible_client.contracts.claims import ClaimArtifact, parse_claim
from cruxible_client.contracts.documents import DocumentLifecycle, DocumentShell
from cruxible_client.contracts.kits import (
    InstalledKit,
    KitAddRequest,
    KitArtifact,
    KitArtifactBytes,
    KitBuildRequest,
    KitBundle,
    KitChangeResult,
    KitManifest,
    KitProvider,
    KitProviderFile,
    KitRemoveRequest,
    KitStatus,
)
from cruxible_client.contracts.policies import (
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
)
from cruxible_client.contracts.query.definitions import (
    QueryDefinition,
    QueryDefinitionSpec,
    QueryEvaluationPolicy,
    parse_query_definition,
)
from cruxible_client.contracts.query.grammar import (
    QueryBudgets,
    QueryClaimValueRef,
    QueryEntry,
    QueryProjection,
    QueryProjectionField,
)
from cruxible_client.kits import read_kit_directory, write_kit_directory
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.claims.artifact_references import REFERENCE_FIELDS
from cruxible_core.errors import DataValidationError, RequestRefusedError
from cruxible_core.governance.keys import generate_client_principal_key
from cruxible_core.ledger.signing import LocalEd25519ApprovalSigner
from cruxible_core.runtime import playbill_api
from cruxible_core.runtime.permissions import reset_permissions
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.app import create_app
from cruxible_core.server.credentials import reset_runtime_credential_store
from cruxible_core.server.registry import get_registry, reset_registry
from tests.core_support._subject_kind_support import declare_by_slug
from tests.core_support._support import build_inputs, restamp_state_root
from tests.core_support._world_templates import TEMPLATES, copy_template
from tests.support.claim_types import claim_type as build_claim_type
from tests.support.claim_types import claim_type_changes

SEATS = "acme.account.seats"
PLAN = "acme.account.plan"
OWNER = "acme.account.owner"
UNOWNED = "other.thing.flag"


def _installed(status: KitStatus) -> tuple[InstalledKit, ...]:
    """The kits these tests add: every instance also holds creation's base kit."""

    return tuple(kit for kit in status.kits if kit.kit_id != "base")


def _path(predicate: str) -> str:
    kind, _, name = predicate.rpartition(".")
    return f"claim-types/{kind}/{name}.json"


class _World:
    def __init__(self, http: TestClient, instance_id: str, reviewer_key: Path, workspace: Path):
        self.http = http
        self.instance_id = instance_id
        self.reviewer_key = reviewer_key
        transport = CruxibleClient(base_url="http://cruxible")
        transport._client = http  # type: ignore[assignment]
        self.pb = Cruxible._from_client(transport, instance_id=instance_id, workspace=workspace)

    def tree(self) -> dict[str, bytes]:
        instance = get_playbill_manager().get(self.instance_id)
        return dict(instance.immutable_tree_at(instance.accepted_coordinate().git_oid))

    def claim_type(self, predicate: str) -> ClaimType:
        path = _path(predicate)
        return parse_claim_type(self.tree()[path], path=path)

    def activate(self, proposal_id: str) -> None:
        base = f"/api/v1/{self.instance_id}/proposals/{proposal_id}"
        activated = self.http.post(f"{base}/activate")
        assert activated.status_code == 200, activated.text
        assert activated.json()["status"] == "accepted", activated.text

    def settle(self, result: KitChangeResult) -> None:
        if result.status == "accepted":
            # The policy required no approval, so the change landed at once.
            return
        assert result.status == "proposed" and result.proposal_id is not None, result
        if result.approval_required:
            self.approve(result.proposal_id)
        else:
            self.activate(result.proposal_id)

    def approve(self, proposal_id: str) -> None:
        base = f"/api/v1/{self.instance_id}/proposals/{proposal_id}"
        challenge = self.http.post(f"{base}/approval-challenge", json={"signer_id": "reviewer"})
        assert challenge.status_code == 200, challenge.text
        body = challenge.json()
        signer = LocalEd25519ApprovalSigner.open(
            signer_id="reviewer",
            private_key_path=self.reviewer_key,
            expected_public_key=body["signer_principal"]["public_key"],
            forbidden_roots=(),
        )
        attestation = signer.sign(ApprovalStatement.model_validate(body["statement"]))
        approved = self.http.post(
            f"{base}/approvals", json={"attestation": attestation.model_dump(mode="json")}
        )
        assert approved.status_code == 200, approved.text
        # The approval that completes the candidate activates it.
        assert approved.json()["activation"]["status"] == "accepted", approved.text

    def author(
        self,
        *definitions: ClaimType,
        successions: tuple[ClaimType, ...] = (),
        dependents: tuple[ClaimTypeSuccessionDependent, ...] = (),
    ) -> None:
        with self.pb.tx(because="Shape the account vocabulary.", accept="never") as tx:
            tx.add_definitions(
                *(
                    ClaimTypeInput(kind="claim_type", claim_type=definition)
                    for definition in definitions
                ),
                *(
                    ClaimTypeSuccessionInput(
                        kind="claim_type_succession",
                        successor=successor,
                        dependents=dependents,
                    )
                    for successor in successions
                ),
            )
        assert tx.receipt is not None and tx.receipt.proposal_id is not None, tx.receipt
        self.approve(tx.receipt.proposal_id)
        self.pb.refresh()

    def succeed(
        self,
        predicate: str,
        schema: dict[str, object],
        dependents: tuple[ClaimTypeSuccessionDependent, ...] = (),
    ) -> None:
        current = self.claim_type(predicate)
        successor = current.model_copy(
            update=claim_type_changes(
                value_type=schema,
                lifecycle=ArtifactLifecycle(predecessor_digest=claim_type_digest(current).tagged),
            )
        )
        self.author(successions=(successor,), dependents=dependents)

    def build(
        self, version: str, owns: tuple[str, ...] = ("acme.",), kit_id: str = "acme"
    ) -> KitBundle:
        return playbill_api.playbill_kit_build(
            self.instance_id,
            KitBuildRequest(kit_id=kit_id, version=version, owns=owns),
        ).bundle

    def add(self, bundle: KitBundle, **options: object) -> KitChangeResult:
        before = self.tree()
        result = playbill_api.playbill_kit_add(
            self.instance_id,
            KitAddRequest(bundle=bundle, source="test", dry_run=False, **options),  # type: ignore[arg-type]
        )
        if result.status == "proposed":
            # Proposing lands nothing; the ordinary activation does.
            assert self.tree() == before
            self.settle(result)
        return result


def _kit_preview(world, request):
    return playbill_api.playbill_kit_add(world.instance_id, request)


def _claim_type(predicate: str, schema: dict[str, object]) -> ClaimType:
    kind = predicate.rpartition(".")[0]
    return build_claim_type(predicate=predicate, value_type=schema, allowed_subject_kinds=(kind,))


def _workspace(root: Path) -> Path:
    workspace = root / "workspace"
    (workspace / ".cruxible").mkdir(parents=True)
    (workspace / ".cruxible" / "files.yaml").write_text(
        "tag: playbill-source-catalog-v1\ncatalog_kind: portable\nentries: []\n",
        encoding="utf-8",
    )
    return workspace


@pytest.fixture
def worlds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[_World, _World]]:
    """A publisher instance and a consumer instance on one daemon."""

    yield from _open_worlds(tmp_path, monkeypatch, independent=False)


@pytest.fixture
def strict_worlds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[_World, _World]]:
    """The same pair, with a consumer that requires independent approval."""

    yield from _open_worlds(tmp_path, monkeypatch, independent=True)


def _fresh_open_worlds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, independent: bool
) -> Iterator[tuple[_World, _World]]:
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(tmp_path / "server-state"))
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()
    with TestClient(create_app()) as client:
        opened = []
        for name in ("publisher", "consumer"):
            registered = get_registry().create_governed_instance_with_id(f"inst_kit_{name}")
            managed = Path(registered.record.location)
            keys = [
                generate_client_principal_key(
                    tmp_path / f"{name}-{principal}-custody",
                    principal_id=principal,
                    kind="ordinary",
                    forbidden_roots=(managed,),
                )
                for principal in ("operator", "reviewer")
            ]
            instance_id = registered.record.instance_id
            initialized = client.post(
                f"/api/v1/{instance_id}/init",
                json={
                    "require_independent_approval": independent and name == "consumer",
                    "principals": [key.principal.model_dump(mode="json") for key in keys],
                },
            )
            assert initialized.status_code == 200, initialized.text
            opened.append(
                _World(client, instance_id, keys[1].private_key_path, _workspace(tmp_path / name))
            )
        yield opened[0], opened[1]
    get_playbill_manager().clear()
    reset_runtime_credential_store()
    reset_registry()
    reset_permissions()


def _build_worlds(root: Path, independent: bool) -> tuple[tuple[str, Path, Path], ...]:
    """Open the publisher/consumer pair under ``root`` as the fixture does, then stop."""

    with pytest.MonkeyPatch.context() as build:
        opened = _fresh_open_worlds(root, build, independent=independent)
        pair = next(opened)
        for _ in opened:
            pass
    return tuple(
        (
            world.instance_id,
            world.reviewer_key.relative_to(root),
            Path(world.pb._workspace).relative_to(root),
        )
        for world in pair
    )


def _open_worlds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, independent: bool
) -> Iterator[tuple[_World, _World]]:
    """The pair, copied from this process's template pair when one applies."""

    template = TEMPLATES.template(
        ("kit_worlds", independent, build_inputs()), lambda root: _build_worlds(root, independent)
    )
    copied = None if template is None else copy_template(template, tmp_path)
    if template is None or copied is None:
        yield from _fresh_open_worlds(tmp_path, monkeypatch, independent=independent)
        return
    TEMPLATES.copies += 1
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(tmp_path / "server-state"))
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()
    restamp_state_root(tmp_path / "server-state")
    with TestClient(create_app()) as client:
        publisher, consumer = (
            _World(client, instance_id, tmp_path / reviewer_key, tmp_path / workspace)
            for instance_id, reviewer_key, workspace in template.value
        )
        yield publisher, consumer
    get_playbill_manager().clear()
    reset_runtime_credential_store()
    reset_registry()
    reset_permissions()


def _missing_provider() -> KitProvider:
    return KitProvider(
        provider_id="kit-call",
        package="kit-call",
        version="0.2.0",
        wheel=KitProviderFile(
            filename="kit_call-0.2.0-py3-none-any.whl", sha256="sha256:" + "1" * 64
        ),
        lock=KitProviderFile(filename="uv.lock", sha256="sha256:" + "2" * 64),
        operations=("local.increment",),
        delivery="index",
    )


def _missing_provider_bundle(contents: dict[str, bytes]) -> KitBundle:
    from cruxible_core.service.kits import _artifact_state

    return KitBundle(
        manifest=KitManifest(
            kit_id="acme",
            version="1.0.0",
            owns=("acme.",),
            providers=(_missing_provider(),),
            artifacts=tuple(
                KitArtifact(
                    path=path, artifact_digest=_artifact_state(path, contents[path]).artifact_digest
                )
                for path in sorted(contents)
            ),
        ),
        artifacts=tuple(KitArtifactBytes.of(path, contents[path]) for path in sorted(contents)),
    )


def test_missing_provider_preview_groups_new_authoring_errors_without_install_or_proposal(
    strict_worlds: tuple[_World, _World], monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    from cruxible_client.contracts.claim_types import ClaimPrecedence, render_claim_type
    from cruxible_client.contracts.query.definitions import render_query_definition
    from cruxible_client.contracts.query.grammar import (
        QueryClaimFieldRef,
        QueryComparisonFilter,
        QueryLiteralRef,
    )
    from cruxible_core.service import kits

    _, consumer = strict_worlds
    before = consumer.tree()

    def forbidden(*args: object, **kwargs: object) -> typing.NoReturn:
        pytest.fail("preview tried to install, connect or propose")

    for name in ("_inspect_staged", "_install_providers", "_submit"):
        monkeypatch.setattr(kits, name, forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    # The publisher's exact digest cannot resolve until the consumer prepares
    # the missing build. Full admission here would give a false pin_unresolved.
    pin = ArtifactPin(
        role="provider",
        target=ArtifactIdentity(kind="Provider", name=_missing_provider().build),
        artifact_digest="sha256:" + "3" * 64,
    )
    pinned = _claim_type(SEATS, {"type": "integer"}).model_copy(update={"pins": (pin,)})
    valid = {_path(SEATS): render_claim_type(pinned)}
    clean = _kit_preview(consumer, KitAddRequest(bundle=_missing_provider_bundle(valid)))
    assert clean.status == "would_propose" and clean.approval_required
    assert clean.detail == kits.KIT_PREVIEW_AWAITING_INSTALL
    assert [step.action for step in clean.providers] == ["would_install"]
    contents = {}
    for predicate in (SEATS, PLAN):
        legacy = _claim_type(predicate, {"type": "integer"}).model_copy(
            update={
                "pins": (pin,),
                "precedence": ClaimPrecedence(
                    roles=("normative", "environment_binding", "observation", "derivation"),
                    revisable_by_procedures=("observation", "derivation"),
                ),
            }
        )
        contents[_path(predicate)] = render_claim_type(legacy)
    query = _query("acme.accounts", (SEATS,)).query_definition
    where = QueryComparisonFilter(
        left=QueryClaimFieldRef(binding="item", predicate=SEATS, field="role"),
        operator="eq",
        right=QueryLiteralRef(value="environment_binding"),
        value_type="string",
    )
    contents["query-definitions/acme.accounts.json"] = render_query_definition(
        QueryDefinition.model_validate({**query.model_dump(mode="json"), "where": where})
    )
    for paths in ([_path(SEATS)], ["query-definitions/acme.accounts.json"], list(contents)):
        bundle = _missing_provider_bundle({path: contents[path] for path in paths})
        result = _kit_preview(consumer, KitAddRequest(bundle=bundle))
        assert result.status == "would_block" and result.detail is not None, result
        assert "environment_binding" in result.detail
        assert "pin_unresolved" not in result.detail
        if _path(SEATS) in paths:
            assert "cruxible.claim_type.retired_claim_role" in result.detail
        if "query-definitions/acme.accounts.json" in paths:
            assert "cruxible.query_definition.retired_claim_role" in result.detail
        if len(paths) > 1:
            assert "(2 definitions)" in result.detail
        assert {step.path for step in result.plan} == set(paths)
        assert result.providers == clean.providers
        assert result.coordinate == clean.coordinate and result.coordinate is not None
        assert result.proposal_id is None
    assert consumer.tree() == before
    assert not _kit_proposals(consumer, "acme")


def test_missing_provider_preview_compares_only_writes_to_accepted_legacy_roles(
    worlds: tuple[_World, _World],
) -> None:
    from cruxible_client.contracts.claim_types import render_claim_type
    from cruxible_core.service.kits import KIT_PREVIEW_AWAITING_INSTALL

    _, consumer = worlds
    # Genesis carries this historical precedence. A release can carry it too.
    alias = consumer.claim_type("semantic.alias")
    assert "environment_binding" in alias.precedence.roles
    edited = alias.model_copy(update={"description": "Edited legacy alias."})
    widened = edited.model_copy(
        update={"permitted_roles": ("environment_binding", *alias.permitted_roles)}
    )
    path = _path(alias.predicate)
    for value, keep, action in (
        (alias, (), "unchanged"),
        (edited, (), "replace"),
        (widened, (alias.identity.qualified,), "keep"),
        (widened, (), "replace"),
    ):
        bundle = _missing_provider_bundle(
            {
                _path(SEATS): render_claim_type(_claim_type(SEATS, {"type": "integer"})),
                path: render_claim_type(value),
            }
        )
        preview = _kit_preview(consumer, KitAddRequest(bundle=bundle, keep=keep))
        assert {row.path: row.action for row in preview.plan}.get(path) == action, preview
        if value is widened and not keep:
            assert preview.status == "would_block"
            assert preview.detail and "permitted_roles" in preview.detail
        else:
            assert preview.status == "would_propose" and not preview.approval_required
            assert preview.detail == KIT_PREVIEW_AWAITING_INSTALL


def test_a_release_installs_byte_identical_and_reinstalling_it_changes_nothing(
    worlds: tuple[_World, _World],
) -> None:
    publisher, consumer = worlds
    publisher.author(
        _claim_type(SEATS, {"type": "integer"}),
        _claim_type(PLAN, {"type": "string"}),
        _claim_type(UNOWNED, {"type": "boolean"}),
    )
    # History before the first release must not leak into it.
    publisher.succeed(SEATS, {"type": "integer", "minimum": 0})

    release = publisher.build("1.0.0")

    assert [item.path for item in release.manifest.artifacts] == [_path(PLAN), _path(SEATS)]
    assert all(b'"predecessor_digest": null' in content for content in release.contents().values())
    added = consumer.add(release)
    # No approval is required here, so the install lands at once.
    assert added.status == "accepted"
    assert added.transition == "install"
    assert added.provenance is not None
    assert added.provenance.instance_id == publisher.instance_id
    assert {item.action for item in added.plan} == {"add"}
    tree = consumer.tree()
    for path, content in release.contents().items():
        assert tree[path] == content
    status = playbill_api.playbill_kit_status(consumer.instance_id)
    assert [(kit.kit_id, kit.version, kit.drifted) for kit in _installed(status)] == [
        ("acme", "1.0.0", ())
    ]
    assert consumer.add(release).status == "unchanged"


def test_an_upgrade_is_the_consumers_diff_against_a_self_contained_release(
    worlds: tuple[_World, _World],
) -> None:
    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}), _claim_type(PLAN, {"type": "string"}))
    first = publisher.build("1.0.0")
    consumer.add(first)
    installed_seats = claim_type_digest(consumer.claim_type(SEATS)).tagged

    publisher.succeed(SEATS, {"type": "integer", "minimum": 0})
    publisher.succeed(SEATS, {"type": "integer", "minimum": 1})
    publisher.author(_claim_type(OWNER, {"type": "string"}))
    second = publisher.build("1.1.0")

    # The release carries no history of its own; the consumer supplies it.
    assert all(b'"predecessor_digest": null' in content for content in second.contents().values())
    assert second.contents()[_path(PLAN)] == first.contents()[_path(PLAN)]
    upgraded = consumer.add(second)

    assert {(item.path, item.action) for item in upgraded.plan} == {
        (_path(OWNER), "add"),
        (_path(PLAN), "unchanged"),
        (_path(SEATS), "replace"),
    }
    seats = consumer.claim_type(SEATS)
    assert seats.lifecycle.predecessor_digest == installed_seats
    assert seats.value.kind == "int" and seats.value.min == 1
    assert consumer.tree()[_path(OWNER)] == second.contents()[_path(OWNER)]
    assert _installed(playbill_api.playbill_kit_status(consumer.instance_id))[0].drifted == ()


def test_a_later_release_installs_fresh_on_its_own(worlds: tuple[_World, _World]) -> None:
    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}))
    publisher.build("1.0.0")
    publisher.succeed(SEATS, {"type": "integer", "minimum": 0})
    later = publisher.build("1.1.0")

    added = consumer.add(later)

    assert [(item.path, item.action) for item in added.plan] == [(_path(SEATS), "add")]
    assert consumer.tree()[_path(SEATS)] == later.contents()[_path(SEATS)]


def _record_account_value(
    world: _World,
    slug: str,
    predicate: str,
    value: object,
    *,
    because: str = "Record Acme's account value.",
) -> None:
    """Declare ``acme.account`` keyed by its slug and record one Claim on it."""

    with world.pb.tx(because=because, accept="never") as tx:
        declare_by_slug(tx, "acme.account")
        tx.put_raw("acme.account", slug, {predicate: value}, role="observation")
    assert tx.receipt is not None and tx.receipt.proposal_id is not None, tx.receipt
    world.approve(tx.receipt.proposal_id)
    world.pb.refresh()


def _claim_paths(world: _World, predicate: str) -> list[str]:
    """The world's Claim paths about ``predicate`` (each Subject's key Claim aside)."""

    tree = world.tree()
    return [
        path
        for path in tree
        if path.startswith("claims/")
        and parse_claim(tree[path], path=path).statement.predicate == predicate
    ]


@pytest.mark.parametrize(
    ("predicate", "schema", "value", "successor_schema"),
    [
        (SEATS, {"type": "integer"}, 50, {"type": "integer", "minimum": 0}),
        (
            "acme.account.status",
            {"type": "string"},
            "ready",
            {"type": "string", "enum": ["ready", "done"]},
        ),
    ],
)
def test_changing_a_claim_type_carries_its_live_claims_as_a_succession_would(
    worlds: tuple[_World, _World],
    predicate: str,
    schema: dict[str, object],
    value: object,
    successor_schema: dict[str, object],
) -> None:
    from cruxible_client.contracts.get_reads import GetRequest
    from cruxible_core.service.discovery.get import service_playbill_get
    from cruxible_core.service.floor.floor import service_export_playbill_floor
    from cruxible_core.storage.cas import BodyAccessContext

    publisher, consumer = worlds
    publisher.author(_claim_type(predicate, schema))
    consumer.add(publisher.build("1.0.0"))
    _record_account_value(
        consumer,
        "acme",
        predicate,
        value,
        because="Record Acme's account value.",
    )
    claim_paths = _claim_paths(consumer, predicate)
    assert len(claim_paths) == 1
    before = parse_claim(consumer.tree()[claim_paths[0]], path=claim_paths[0])

    publisher.succeed(predicate, successor_schema)
    upgraded = consumer.add(publisher.build("1.1.0"))

    # Dependents are counted, not listed, and carried to the replacement.
    (seats,) = (item for item in upgraded.plan if item.path == _path(predicate))
    assert (seats.action, seats.dependent_count) == ("replace", 1)
    assert claim_paths[0] not in {item.path for item in upgraded.plan}
    carried = consumer.tree()[claim_paths[0]]
    assert claim_type_digest(consumer.claim_type(predicate)).tagged.encode("ascii") in carried

    # A carry keeps the Claim's backing, but this revision's reason is the kit
    # change's, resolved by the same accepting admission for get and the floor.
    instance = get_playbill_manager().get(consumer.instance_id)
    claim = parse_claim(carried, path=claim_paths[0])
    assert claim.statement.object == before.statement.object
    assert claim.backing == before.backing
    evidence = service_playbill_get(
        instance,
        request=GetRequest(ref=claim.identity.qualified, detail="evidence"),
        access=BodyAccessContext(principal_id="operator", can_read_body=True),
    ).evidence
    assert evidence is not None
    assert evidence.rationale == "Upgrade kit acme from 1.0.0 to 1.1.0."
    files = service_export_playbill_floor(instance)
    with instance.accepted_history_reader() as history:
        change = json.loads(files[f"changes/{history.sequence:020d}.json"])
    assert change["rationale"] == [evidence.rationale]


def test_a_kit_upgrade_carries_a_replace_claim_types_claims_with_their_backing(
    worlds: tuple[_World, _World],
) -> None:
    """The distro's rule b: a carry is not a revision, whatever the ClaimType says."""

    from cruxible_client.contracts.canonical import canonical_bytes
    from cruxible_client.contracts.policies import ClaimEvidenceAdmissionPolicy

    publisher, consumer = worlds
    replacing = _claim_type(SEATS, {"type": "integer"}).model_copy(
        update={
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(),
            "evidence_requirement": "self",
            "revision_evidence": "replace",
            "default_role": "observation",
        }
    )
    publisher.author(ClaimType.model_validate(replacing.model_dump(mode="python")))
    consumer.add(publisher.build("1.0.0"))
    _record_account_value(
        consumer,
        "acme",
        SEATS,
        50,
        because="The contract says 50 seats.",
    )
    (claim_path,) = _claim_paths(consumer, SEATS)
    before = parse_claim(consumer.tree()[claim_path], path=claim_path)

    publisher.succeed(SEATS, {"type": "integer", "minimum": 0})
    upgraded = consumer.add(publisher.build("1.1.0"))

    (seats,) = (item for item in upgraded.plan if item.path == _path(SEATS))
    assert seats.dependent_count == 1
    carried = parse_claim(consumer.tree()[claim_path], path=claim_path)
    assert (
        carried.statement.claim_type_digest == claim_type_digest(consumer.claim_type(SEATS)).tagged
    )
    assert canonical_bytes(carried.backing.model_dump(mode="json")) == canonical_bytes(
        before.backing.model_dump(mode="json")
    )


def test_a_local_edit_takes_the_release_by_default_and_says_it_overwrites_your_edit(
    worlds: tuple[_World, _World],
) -> None:
    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}), _claim_type(PLAN, {"type": "string"}))
    consumer.add(publisher.build("1.0.0"))
    consumer.succeed(PLAN, {"type": "string", "minLength": 1})
    assert _installed(playbill_api.playbill_kit_status(consumer.instance_id))[0].drifted == (
        _path(PLAN),
    )

    publisher.succeed(PLAN, {"type": "string", "maxLength": 64})
    upgraded = consumer.add(publisher.build("1.1.0"))

    assert upgraded.status == "accepted"
    assert upgraded.transition == "upgrade" and upgraded.installed_version == "1.0.0"
    assert [(item.path, item.action, item.consequence) for item in upgraded.plan] == [
        (_path(PLAN), "replace", "overwrites_your_edit"),
        (_path(SEATS), "unchanged", None),
    ]
    assert consumer.claim_type(PLAN).value.max_len == 64
    assert _installed(playbill_api.playbill_kit_status(consumer.instance_id))[0].drifted == ()


def test_keeping_a_local_edit_records_it_so_the_next_upgrade_does_not_ask_again(
    worlds: tuple[_World, _World],
) -> None:
    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}), _claim_type(PLAN, {"type": "string"}))
    consumer.add(publisher.build("1.0.0"))
    consumer.succeed(PLAN, {"type": "string", "minLength": 1})
    publisher.succeed(PLAN, {"type": "string", "maxLength": 64})
    release = publisher.build("1.1.0")

    kept = consumer.add(release, keep_local_edits=True)

    assert [(item.path, item.action, item.consequence) for item in kept.plan] == [
        (_path(PLAN), "keep", "overwrites_your_edit"),
        (_path(SEATS), "unchanged", None),
    ]
    assert consumer.claim_type(PLAN).value.min_len == 1
    (installed,) = _installed(playbill_api.playbill_kit_status(consumer.instance_id))
    assert installed.drifted == ()
    assert [(item.identity, item.consequence) for item in installed.kept] == [
        (f"ClaimType:{PLAN}", "overwrites_your_edit")
    ]
    # A later release that leaves that definition as it was does not ask again.
    publisher.succeed(SEATS, {"type": "integer", "minimum": 0})
    later = consumer.add(publisher.build("1.2.0"))
    assert {(item.path, item.action) for item in later.plan} == {
        (_path(PLAN), "keep"),
        (_path(SEATS), "replace"),
    }
    assert consumer.claim_type(PLAN).value.min_len == 1


def test_reverting_a_local_edit_is_no_longer_an_edit(worlds: tuple[_World, _World]) -> None:
    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}))
    consumer.add(publisher.build("1.0.0"))
    consumer.succeed(SEATS, {"type": "integer", "minimum": 5})
    consumer.succeed(SEATS, {"type": "integer"})

    # A revert is a new successor with a new digest; content says it is unedited.
    assert _installed(playbill_api.playbill_kit_status(consumer.instance_id))[0].drifted == ()
    publisher.succeed(SEATS, {"type": "integer", "minimum": 0})
    upgraded = consumer.add(publisher.build("1.1.0"))
    assert [(item.action, item.consequence) for item in upgraded.plan] == [("replace", None)]


def test_a_downgrade_needs_allow_downgrade(worlds: tuple[_World, _World]) -> None:
    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}))
    older = publisher.build("1.0.0")
    publisher.succeed(SEATS, {"type": "integer", "minimum": 0})
    consumer.add(publisher.build("1.1.0"))

    refused = consumer.add(older)
    assert (refused.status, refused.transition) == ("blocked", "downgrade")
    assert "older than installed 1.1.0" in (refused.detail or "")

    downgraded = consumer.add(older, allow_downgrade=True)
    assert (downgraded.status, downgraded.transition) == ("accepted", "downgrade")
    assert _installed(playbill_api.playbill_kit_status(consumer.instance_id))[0].version == "1.0.0"


def test_a_dropped_definition_retires_unless_kept_or_depended_on(
    worlds: tuple[_World, _World],
) -> None:
    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}), _claim_type(PLAN, {"type": "string"}))
    consumer.add(publisher.build("1.0.0"))
    _author_query(consumer, _query("local.accounts", (SEATS,)))
    publisher.author(_claim_type(OWNER, {"type": "string"}))
    full = publisher.build("2.0.0")
    # The 2.0.0 release drops SEATS and PLAN and keeps OWNER.
    kept_paths = {_path(OWNER)}
    dropped = KitBundle(
        manifest=full.manifest.model_copy(
            update={
                "artifacts": tuple(
                    item for item in full.manifest.artifacts if item.path in kept_paths
                )
            }
        ),
        artifacts=tuple(item for item in full.artifacts if item.path in kept_paths),
    )

    preview = playbill_api.playbill_kit_add(
        consumer.instance_id, KitAddRequest(bundle=dropped, source="test")
    )
    by_path = {item.path: item for item in preview.plan}
    # Nothing depends on PLAN: it retires. A local query depends on SEATS: kept.
    assert (by_path[_path(PLAN)].action, by_path[_path(PLAN)].consequence) == (
        "retire",
        "release_dropped",
    )
    assert (by_path[_path(SEATS)].action, by_path[_path(SEATS)].dependent_count) == ("keep", 1)

    retired = consumer.add(dropped, retire_dependents=(f"ClaimType:{SEATS}",))
    assert {(item.path, item.action) for item in retired.plan} >= {
        (_path(SEATS), "retire"),
        (_path(PLAN), "retire"),
        (_path(OWNER), "add"),
    }
    assert consumer.claim_type(SEATS).lifecycle.state == "retired"
    query = parse_query_definition(
        consumer.tree()["query-definitions/local.accounts.json"],
        path="query-definitions/local.accounts.json",
    )
    assert query.lifecycle.state == "retired"


def _without(bundle: KitBundle, *predicates: str) -> KitBundle:
    dropped = {_path(predicate) for predicate in predicates}
    return KitBundle(
        manifest=bundle.manifest.model_copy(
            update={
                "artifacts": tuple(
                    item for item in bundle.manifest.artifacts if item.path not in dropped
                )
            }
        ),
        artifacts=tuple(item for item in bundle.artifacts if item.path not in dropped),
    )


def _query_state(world: _World, name: str) -> str:
    path = f"query-definitions/{name}.json"
    return parse_query_definition(world.tree()[path], path=path).lifecycle.state


def test_retiring_dependents_follows_the_dropped_definitions_whole_closure(
    worlds: tuple[_World, _World],
) -> None:
    """F-001: a dependent also reached through a replaced definition still retires."""

    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}), _claim_type(PLAN, {"type": "string"}))
    consumer.add(publisher.build("1.0.0"))
    # Discovered first through PLAN (replaced), but it also pins SEATS (dropped).
    _author_query(consumer, _query("local.accounts", (PLAN, SEATS)))
    publisher.succeed(PLAN, {"type": "string", "minLength": 1})
    release = _without(publisher.build("2.0.0"), SEATS)

    result = consumer.add(release, retire_dependents=(f"ClaimType:{SEATS}",))

    assert result.status == "accepted", result.detail
    by_identity = {item.identity: item for item in result.plan}
    assert by_identity[f"ClaimType:{SEATS}"].action == "retire"
    assert by_identity[f"ClaimType:{SEATS}"].dependent_count == 1
    # The query names PLAN, so replacing PLAN leaves it nothing to restate.
    assert by_identity[f"ClaimType:{PLAN}"].dependent_count == 0
    assert consumer.claim_type(SEATS).lifecycle.state == "retired"
    assert _query_state(consumer, "local.accounts") == "retired"


def test_retiring_dependents_reaches_transitive_dependents(
    worlds: tuple[_World, _World],
) -> None:
    """F-001: a dependent of a dependent retires with the dropped root."""

    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}), _claim_type(PLAN, {"type": "string"}))
    consumer.add(publisher.build("1.0.0"))
    # SEATS <- a local type pinning it <- a local query reading that type: the
    # query reaches SEATS only through the type.
    tier = _claim_type("acme.account.tier", {"type": "string"}).model_copy(
        update={
            "pins": (
                ArtifactPin(
                    role="reads",
                    target=ArtifactIdentity(kind="ClaimType", name=SEATS),
                    artifact_digest=claim_type_digest(consumer.claim_type(SEATS)).tagged,
                ),
            )
        }
    )
    consumer.author(tier)
    _author_query(consumer, _query("local.tiers", ("acme.account.tier",)))
    release = _without(publisher.build("2.0.0"), SEATS)

    preview = playbill_api.playbill_kit_add(
        consumer.instance_id, KitAddRequest(bundle=release, source="test")
    )
    seats = next(item for item in preview.plan if item.path == _path(SEATS))
    assert (seats.action, seats.dependent_count) == ("keep", 2)

    retired = consumer.add(release, retire_dependents=(f"ClaimType:{SEATS}",))

    assert retired.status == "accepted", retired.detail
    assert consumer.claim_type("acme.account.tier").lifecycle.state == "retired"
    assert _query_state(consumer, "local.tiers") == "retired"


def test_a_kept_dropped_definition_stays_the_kits_until_retired_later(
    worlds: tuple[_World, _World],
) -> None:
    """F-002: keeping a dropped definition on one install, retiring it on the next."""

    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}), _claim_type(PLAN, {"type": "string"}))
    consumer.add(publisher.build("1.0.0"))
    _author_query(consumer, _query("local.accounts", (SEATS,)))
    release = _without(publisher.build("2.0.0"), SEATS)

    kept = consumer.add(release)
    assert any(item.path == _path(SEATS) and item.action == "keep" for item in kept.plan)
    status = _installed(playbill_api.playbill_kit_status(consumer.instance_id))[0]
    assert status.version == "2.0.0"
    assert any(item.path == _path(SEATS) for item in status.kept)
    # Still the kit's: removing the kit would retire it.
    removal = playbill_api.playbill_kit_remove(
        consumer.instance_id, KitRemoveRequest(kit_id="acme")
    )
    assert (_path(SEATS), "retire") in {(item.path, item.action) for item in removal.plan}

    # The same release again: the retained record keeps the decision.
    again = consumer.add(release)
    assert again.status == "unchanged"

    retired = consumer.add(release, retire_dependents=(f"ClaimType:{SEATS}",))

    assert retired.status == "accepted", retired.detail
    assert consumer.claim_type(SEATS).lifecycle.state == "retired"
    assert _query_state(consumer, "local.accounts") == "retired"
    status = _installed(playbill_api.playbill_kit_status(consumer.instance_id))[0]
    assert not any(item.path == _path(SEATS) for item in status.kept)


def test_a_kept_definition_stays_held_when_a_release_narrows_its_prefix(
    worlds: tuple[_World, _World],
) -> None:
    """F-002: a kit holds what its receipt records, not only what its prefixes name."""

    publisher, consumer = worlds
    flag = "acme.other.flag"
    publisher.author(_claim_type(SEATS, {"type": "integer"}), _claim_type(flag, {"type": "string"}))
    consumer.add(publisher.build("1.0.0"))
    narrowed = _without(publisher.build("2.0.0"), flag)
    narrowed = narrowed.model_copy(
        update={"manifest": narrowed.manifest.model_copy(update={"owns": ("acme.account.",)})}
    )
    kept = consumer.add(narrowed, keep=(f"ClaimType:{flag}",))
    assert kept.status == "accepted", kept.detail

    # Another kit taking that definition is refused, however its prefix reads.
    publisher.succeed(flag, {"type": "string", "minLength": 1})
    competing = consumer.add(publisher.build("1.0.0", kit_id="beta", owns=("acme.other.",)))
    assert competing.status == "blocked", competing
    assert f"ClaimType:{flag} is held by kit acme" in (competing.detail or "")
    (refusal,) = competing.refusals
    assert refusal.code == "cruxible.kit.ownership_conflict"
    assert refusal.our_prefixes == ("acme.other.",)
    assert refusal.owning_prefix is None
    assert refusal.identity == f"ClaimType:{flag}"
    assert refusal.owning_kit_id == "acme"
    assert "Remove the" in refusal.repair and "kit acme first (kit remove)" in refusal.repair
    assert consumer.claim_type(flag).value.max_len == 256

    # The holder still removes it, as an unedited definition it installed.
    removal = playbill_api.playbill_kit_remove(
        consumer.instance_id, KitRemoveRequest(kit_id="acme", dry_run=False)
    )
    assert removal.status in {"accepted", "proposed"}, removal.detail
    if removal.status == "proposed":
        consumer.settle(removal)
    assert (_path(flag), "retire") in {(item.path, item.action) for item in removal.plan}
    assert consumer.claim_type(flag).lifecycle.state == "retired"


def _identity_rule_type(predicate: str, contract: CaptureContract) -> ClaimType:
    return _claim_type(predicate, {"type": "string"}).model_copy(
        update={
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(
                rules=(
                    ClaimEvidenceAdmissionRule(
                        rule_id="orders",
                        claim_roles=("observation",),
                        capture_contracts=(
                            ArtifactRef(role="capture-contract", target=contract.identity),
                        ),
                        admission="direct",
                        subject_binding="exact_claim_subject",
                    ),
                )
            ),
        }
    )


@pytest.mark.parametrize("rule", ["identity", "exact_digest"])
def test_a_dropped_contract_an_evidence_rule_needs_is_kept_or_retired_with_it(
    worlds: tuple[_World, _World], rule: str
) -> None:
    """F-006: evidence-rule consumers are dependents, though no pin names the contract."""

    publisher, consumer = worlds
    contract = _contract("acme.orders-v1")
    _author_contract(publisher, contract)
    publisher.author(_claim_type(SEATS, {"type": "integer"}))
    consumer.add(publisher.build("1.0.0"))
    local = "local.account.status"
    consumer.author(
        _identity_rule_type(local, contract)
        if rule == "identity"
        else _pinning_type(local, contract)
    )
    full = publisher.build("2.0.0")
    release = KitBundle(
        manifest=full.manifest.model_copy(
            update={
                "artifacts": tuple(
                    item for item in full.manifest.artifacts if item.path != CONTRACT_PATH
                )
            }
        ),
        artifacts=tuple(item for item in full.artifacts if item.path != CONTRACT_PATH),
    )
    installed_contract = consumer.tree()[CONTRACT_PATH]

    # Explicit keep, previewed: kept with no question asked.
    explicit = playbill_api.playbill_kit_add(
        consumer.instance_id,
        KitAddRequest(bundle=release, source="test", keep=("CaptureContract:acme.orders-v1",)),
    )
    planned = next(item for item in explicit.plan if item.path == CONTRACT_PATH)
    assert (planned.action, planned.detail) == ("keep", None)

    # By default the contract a live type's evidence rule needs is kept.
    default = consumer.add(release)
    assert default.status == "accepted", default.detail
    planned = next(item for item in default.plan if item.path == CONTRACT_PATH)
    assert (planned.action, planned.dependent_count) == ("keep", 1)
    assert "retire_dependents" in (planned.detail or "")
    assert consumer.tree()[CONTRACT_PATH] == installed_contract

    # Retiring it on request retires the type that needs it, in one change.
    retired = consumer.add(release, retire_dependents=("CaptureContract:acme.orders-v1",))
    assert retired.status == "accepted", retired.detail
    planned = next(item for item in retired.plan if item.path == CONTRACT_PATH)
    assert (planned.action, planned.dependent_count) == ("retire", 1)
    assert consumer.claim_type(local).lifecycle.state == "retired"
    assert (
        parse_capture_contract(consumer.tree()[CONTRACT_PATH], path=CONTRACT_PATH).lifecycle.state
        == "retired"
    )


@pytest.mark.parametrize("owns", [("acme.account.",), ("acme.",)])
@pytest.mark.parametrize("dry_run", [True, False])
def test_overlapping_ownership_is_refused(
    worlds: tuple[_World, _World], owns: tuple[str, ...], dry_run: bool
) -> None:
    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}), _claim_type(PLAN, {"type": "string"}))
    consumer.add(publisher.build("1.0.0"))

    before = consumer.tree()
    response = consumer.http.post(
        f"/api/v1/{consumer.instance_id}/kits",
        json=KitAddRequest(
            bundle=publisher.build("1.0.0", owns=owns, kit_id="acme-extra"),
            dry_run=dry_run,
            keep=(f"ClaimType:{SEATS}",),
        ).model_dump(mode="json"),
    )
    assert response.status_code == 200, response.text
    overlapping = KitChangeResult.model_validate(response.json())
    assert overlapping.status == ("would_block" if dry_run else "blocked")
    assert "owned by kit acme" in (overlapping.detail or "")
    (refusal,) = overlapping.refusals
    assert refusal.code == "cruxible.kit.ownership_conflict"
    assert refusal.our_prefixes == owns
    assert refusal.owning_prefix == "acme."
    assert refusal.identity is None
    assert refusal.owning_kit_id == "acme"
    assert "Remove the" in refusal.repair and "kit acme first (kit remove)" in refusal.repair
    assert "release that does not own the overlapping prefix" in refusal.repair
    assert consumer.tree() == before


def test_a_consumers_own_definition_is_a_takeover_that_keep_preserves(
    worlds: tuple[_World, _World],
) -> None:
    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}))
    consumer.author(_claim_type(SEATS, {"type": "integer", "minimum": 1}))
    bundle = publisher.build("1.0.0")
    preview = playbill_api.playbill_kit_add(consumer.instance_id, KitAddRequest(bundle=bundle))
    assert preview.status == "would_propose", preview.detail
    assert preview.refusals == ()
    (item,) = preview.plan
    assert (item.action, item.consequence) == ("replace", "takes_over_outside_definition")

    kept = consumer.add(bundle, keep=(f"ClaimType:{SEATS}",))
    assert kept.refusals == ()
    assert kept.plan[0].action == "keep"
    assert kept.plan[0].consequence == "takes_over_outside_definition"
    assert (
        consumer.claim_type(SEATS).value.kind == "int" and consumer.claim_type(SEATS).value.min == 1
    )


@pytest.mark.parametrize("dry_run", [True, False])
def test_reusing_an_installed_kit_id_with_disjoint_prefixes_is_refused(
    worlds: tuple[_World, _World], dry_run: bool
) -> None:
    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}))
    consumer.add(publisher.build("1.0.0"))
    publisher.author(_claim_type("beta.account.flag", {"type": "string"}))
    unrelated = publisher.build("2.0.0", owns=("beta.",))
    before = consumer.tree()
    response = consumer.http.post(
        f"/api/v1/{consumer.instance_id}/kits",
        json=KitAddRequest(bundle=unrelated, dry_run=dry_run).model_dump(mode="json"),
    )
    assert response.status_code == 200, response.text
    result = KitChangeResult.model_validate(response.json())
    assert result.status == ("would_block" if dry_run else "blocked")
    (refusal,) = result.refusals
    assert refusal.code == "cruxible.kit.id_reused"
    assert refusal.owning_kit_id == "acme"
    assert refusal.our_prefixes == ("beta.",)
    assert refusal.installed_prefixes == ("acme.",)
    assert "Remove the" in refusal.repair and "kit acme first (kit remove)" in refusal.repair
    assert consumer.tree() == before
    assert result.plan == ()

    # Removing the installed kit is the exit, not a permanent reservation of its id.
    removal = playbill_api.playbill_kit_remove(
        consumer.instance_id, KitRemoveRequest(kit_id="acme", dry_run=False)
    )
    consumer.settle(removal)
    preview = playbill_api.playbill_kit_add(consumer.instance_id, KitAddRequest(bundle=unrelated))
    assert preview.status == "would_propose", preview.detail
    assert preview.refusals == ()


@pytest.mark.parametrize(
    ("installed_owns", "release_owns"),
    [
        (("acme.",), ("acme.",)),
        (("acme.",), ("acme.", "acme.account.")),
        (("acme.",), ("acme.account.",)),
        (("acme.account.",), ("acme.",)),
    ],
)
def test_a_genuine_upgrade_with_related_prefixes_still_plans_normally(
    worlds: tuple[_World, _World],
    installed_owns: tuple[str, ...],
    release_owns: tuple[str, ...],
) -> None:
    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}))
    consumer.add(publisher.build("1.0.0", owns=installed_owns))
    publisher.succeed(SEATS, {"type": "integer", "minimum": 1})
    result = playbill_api.playbill_kit_add(
        consumer.instance_id,
        KitAddRequest(bundle=publisher.build("2.0.0", owns=release_owns)),
    )
    assert result.status == "would_propose", result.detail
    assert result.transition == "upgrade"
    assert result.refusals == ()
    assert (result.plan[0].identity, result.plan[0].action) == (f"ClaimType:{SEATS}", "replace")


def test_removing_a_kit_retires_what_it_installed(worlds: tuple[_World, _World]) -> None:
    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}), _claim_type(PLAN, {"type": "string"}))
    consumer.add(publisher.build("1.0.0"))

    removed = playbill_api.playbill_kit_remove(
        consumer.instance_id, KitRemoveRequest(kit_id="acme", dry_run=False)
    )
    consumer.settle(removed)

    assert {item.action for item in removed.plan} == {"retire"}
    assert consumer.claim_type(SEATS).lifecycle.state == "retired"
    assert _installed(playbill_api.playbill_kit_status(consumer.instance_id)) == ()


def _author_pair_kinds(world: _World) -> None:
    """An inventory, a component and their pair (occurrence), and a query that walks it."""

    from cruxible_client.contracts.query.authored import QuerySpecInput

    with world.pb.tx(because="Shape the inventory vocabulary.", accept="never") as tx:
        for predicate, value in (
            ("acme.inv.iid", {"type": "string"}),
            ("acme.comp.purl", {"type": "string"}),
            ("acme.occ.inventory", ("acme.inv",)),
            ("acme.occ.component", ("acme.comp",)),
            ("acme.occ.scope", {"type": "string"}),
        ):
            tx.add_definitions(
                ClaimTypeInput(kind="claim_type", claim_type=_claim_type(predicate, value))  # type: ignore[arg-type]
            )
        tx.add_definitions(
            SubjectKindInput(kind="subject_kind", name="acme.inv", keys=("acme.inv.iid",)),
            SubjectKindInput(kind="subject_kind", name="acme.comp", keys=("acme.comp.purl",)),
            SubjectKindInput(
                kind="subject_kind",
                name="acme.occ",
                keys=("acme.occ.inventory", "acme.occ.component"),
            ),
            QueryDefinitionInput(
                kind="query_definition",
                query_definition=QuerySpecInput.model_validate(
                    {
                        "query": "acme.sbom",
                        "params": {"inventory": "subject"},
                        "from": {"i": "acme.inv = $inventory"},
                        "hops": [{"o": "acme.occ{inventory: i} with scope"}],
                        "fields": [{"occurrence": "o.subject_id"}, "o.scope"],
                    }
                ),
            ),
        )
    assert tx.receipt is not None and tx.receipt.proposal_id is not None, tx.receipt
    world.approve(tx.receipt.proposal_id)
    world.pb.refresh()


def test_removing_a_kit_retires_its_queries_with_the_kinds_they_walk(
    worlds: tuple[_World, _World],
) -> None:
    """A pair hop is checked for a query that will run, not one retiring with its kinds.

    The pair kind's endpoint ClaimTypes are frozen for life (R13), so the removal
    keeps them and retires everything else the kit owns, in one change.
    """

    publisher, consumer = worlds
    _author_pair_kinds(publisher)
    consumer.add(publisher.build("1.0.0"))
    pair_kinds = {"acme.inv", "acme.comp", "acme.occ"}

    def listed() -> set[str]:
        return {row.kind for row in playbill_api.playbill_orient(consumer.instance_id).kinds or ()}

    assert pair_kinds <= listed()

    preview = playbill_api.playbill_kit_remove(
        consumer.instance_id, KitRemoveRequest(kit_id="acme")
    )
    assert preview.status == "would_propose", preview.detail
    removed = playbill_api.playbill_kit_remove(
        consumer.instance_id, KitRemoveRequest(kit_id="acme", dry_run=False)
    )
    consumer.settle(removed)

    actions = {item.identity: item.action for item in removed.plan}
    assert actions["QueryDefinition:acme.sbom"] == "retire"
    assert actions["SubjectKind:acme.occ"] == "retire"
    assert actions["ClaimType:acme.occ.scope"] == "retire"
    assert actions["ClaimType:acme.occ.inventory"] == "keep"
    assert actions["ClaimType:acme.occ.component"] == "keep"
    assert _query_state(consumer, "acme.sbom") == "retired"
    assert consumer.claim_type("acme.occ.inventory").lifecycle.state == "live"
    assert _installed(playbill_api.playbill_kit_status(consumer.instance_id)) == ()
    # Orient stops listing the retired kinds, though the kept endpoint
    # ClaimTypes still name them.
    assert not pair_kinds & listed()


def _record_seats(world: _World, slug: str) -> None:
    """Accept one Claim of the kit's SEATS about a consumer-declared account."""

    _record_account_value(
        world,
        slug,
        SEATS,
        50,
        because="Record the account's seats.",
    )


def _kit_proposals(world: _World, kit_id: str) -> list[str]:
    return [
        entry.proposal_id
        for entry in playbill_api.playbill_list_proposals(world.instance_id).entries
        if f"/kit-{kit_id}-" in (entry.target_ref or "")
    ]


def test_a_removal_that_would_strand_claims_says_how_many_and_records_nothing(
    worlds: tuple[_World, _World],
) -> None:
    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}))
    consumer.add(publisher.build("1.0.0"))
    _record_seats(consumer, "acme")
    head = get_playbill_manager().get(consumer.instance_id).accepted_coordinate().git_oid

    preview = playbill_api.playbill_kit_remove(
        consumer.instance_id, KitRemoveRequest(kit_id="acme")
    )
    assert preview.status == "would_block"
    assert preview.detail is not None
    (claim_path,) = _claim_paths(consumer, SEATS)
    claim_id = claim_path.rsplit("/", 1)[-1].removesuffix(".json")
    assert (
        "cruxible.change_set.incomplete_closure: 1 live artifact(s) outside this change depend "
        f"on definitions it retires or replaces: 1 Claim(s) of 1 ClaimType(s) ({SEATS} 1; "
        f"e.g. Claim:{claim_id})."
    ) in preview.detail
    assert "cruxible retire KIND/ID --with-claims" in preview.detail
    # The record's per-dependent digests stay out of the answer.
    assert "sha256:" not in preview.detail

    before = playbill_api.playbill_list_proposals(consumer.instance_id).entries
    blocked = playbill_api.playbill_kit_remove(
        consumer.instance_id, KitRemoveRequest(kit_id="acme", dry_run=False, at=head)
    )
    assert blocked.status == "blocked"
    assert blocked.proposal_id is None
    assert blocked.detail == preview.detail
    # Blocked at the head its preview saw: nothing is recorded.
    assert playbill_api.playbill_list_proposals(consumer.instance_id).entries == before
    assert get_playbill_manager().get(consumer.instance_id).accepted_coordinate().git_oid == head


def test_a_removal_whose_head_moves_after_its_check_refuses_and_records_nothing(
    worlds: tuple[_World, _World], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Checked clean at one head, a Claim on the retiring ClaimType lands before submit.

    The submission is bound to the head its check saw: it refuses state_moved
    before evaluating, so the refusal the new head would give is never published.
    """

    from cruxible_core.errors import ChangeRefusedError
    from cruxible_core.proposals.proposals import ProposalService

    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}))
    consumer.add(publisher.build("1.0.0"))
    before = _kit_proposals(consumer, "acme")
    original = ProposalService.submit
    moved: list[str] = []

    def submit(self: ProposalService, **kwargs: typing.Any) -> typing.Any:
        if not moved and "/kit-acme-" in kwargs["request"].target_ref:
            moved.append(kwargs["request"].proposed_base_oid)
            _record_seats(consumer, "acme")
        return original(self, **kwargs)

    monkeypatch.setattr(ProposalService, "submit", submit)
    with pytest.raises(ChangeRefusedError) as refused:
        playbill_api.playbill_kit_remove(
            consumer.instance_id, KitRemoveRequest(kit_id="acme", dry_run=False)
        )

    assert refused.value.error_code == "cruxible.preview.state_moved"
    head = get_playbill_manager().get(consumer.instance_id).accepted_coordinate().git_oid
    assert moved and moved[0] != head
    assert _kit_proposals(consumer, "acme") == before
    assert consumer.claim_type(SEATS).lifecycle.state == "live"


def test_removing_a_kit_that_is_not_installed_is_refused_naming_the_installed_ones(
    worlds: tuple[_World, _World],
) -> None:
    from cruxible_core.errors import RequestRefusedError

    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}))
    consumer.add(publisher.build("1.0.0"))

    with pytest.raises(RequestRefusedError) as refused:
        playbill_api.playbill_kit_remove(consumer.instance_id, KitRemoveRequest(kit_id="nokit"))

    assert refused.value.error_code == "cruxible.kit.not_installed"
    assert "installed: acme" in str(refused.value)


def test_a_kit_needs_the_approval_the_consumer_policy_requires(
    strict_worlds: tuple[_World, _World],
) -> None:
    publisher, consumer = strict_worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}))
    proposed = playbill_api.playbill_kit_add(
        consumer.instance_id,
        KitAddRequest(bundle=publisher.build("1.0.0"), source="test", dry_run=False),
    )

    assert proposed.status == "proposed" and proposed.approval_required
    assert proposed.proposal_id is not None
    refused = consumer.http.post(
        f"/api/v1/{consumer.instance_id}/proposals/{proposed.proposal_id}/activate"
    )
    assert refused.status_code != 200 or refused.json()["status"] != "accepted"
    consumer.settle(proposed)
    assert _path(SEATS) in consumer.tree()


def test_a_release_travels_as_a_directory_through_the_http_client(
    worlds: tuple[_World, _World], tmp_path: Path
) -> None:
    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}))
    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = publisher.http  # type: ignore[assignment]

    built = transport.build_kit(
        publisher.instance_id,
        KitBuildRequest(kit_id="acme", version="1.0.0", owns=("acme.",)),
    )
    directory = tmp_path / "acme-1.0.0"
    write_kit_directory(built.bundle, directory)
    assert (directory / "cruxible-kit.json").is_file()
    assert (directory / "artifacts" / _path(SEATS)).read_bytes() == built.bundle.contents()[
        _path(SEATS)
    ]
    read_back = read_kit_directory(directory)
    assert read_back == built.bundle

    proposed = transport.add_kit(
        consumer.instance_id,
        KitAddRequest(bundle=read_back, source=directory.name, dry_run=False),
    )
    consumer.settle(proposed)
    status = transport.kit_status(consumer.instance_id)
    assert [(kit.kit_id, kit.source) for kit in _installed(status)] == [("acme", "acme-1.0.0")]

    (directory / "artifacts" / "claim-types" / "stray.json").write_bytes(b"{}\n")
    with pytest.raises(ValueError, match="does not match its manifest"):
        read_kit_directory(directory)


def test_an_unpinned_kit_add_whose_head_moves_after_evaluation_refuses_typed_and_retries(
    worlds: tuple[_World, _World], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent acceptance between evaluation and publication of a commit with no
    ``at``: the add refuses ``state_moved`` with the add itself as its repair, publishes
    nothing, and the caller's second add lands."""

    from cruxible_client.contracts.repairs import RepairOperation
    from cruxible_core.proposals.proposals import ProposalService

    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}))
    release = publisher.build("1.0.0")
    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = consumer.http  # type: ignore[assignment]
    original = ProposalService._evaluate_admission
    moved: list[bool] = []

    def evaluate_then_move(self: ProposalService, **kwargs: typing.Any) -> typing.Any:
        evaluated = original(self, **kwargs)
        if not moved and "/kit-acme-" in kwargs["request"].target_ref:
            moved.append(True)
            consumer.author(_claim_type(UNOWNED, {"type": "boolean"}))
        return evaluated

    monkeypatch.setattr(ProposalService, "_evaluate_admission", evaluate_then_move)
    with pytest.raises(Exception) as refused:
        transport.add_kit(
            consumer.instance_id, KitAddRequest(bundle=release, source="test", dry_run=False)
        )

    assert moved == [True]
    assert getattr(refused.value, "error_code", None) == "cruxible.preview.state_moved"
    assert getattr(refused.value, "repair", None) == RepairOperation(
        operation="cruxible.kit.add", arguments={"dry_run": False}
    )
    proposals = consumer.http.get(f"/api/v1/{consumer.instance_id}/proposals").json()
    assert not [entry for entry in proposals["entries"] if "/kit-acme-" in entry["target_ref"]]
    assert _path(SEATS) not in consumer.tree()
    assert _installed(playbill_api.playbill_kit_status(consumer.instance_id)) == ()
    # The caller runs it again, at the moved head.
    assert consumer.add(release).status == "accepted"
    assert _path(SEATS) in consumer.tree()


def test_a_build_with_nothing_owned_is_refused(worlds: tuple[_World, _World]) -> None:
    publisher, _consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}))

    with pytest.raises(DataValidationError, match="no live definitions"):
        publisher.build("1.0.0", owns=("nothing.",))


def _contract(name: str, *, max_rows: int = 4, predecessor: str | None = None) -> CaptureContract:
    from cruxible_client.contracts.capture_contract_inputs import (
        CaptureContractInputRecord,
        lower_capture_contract_input,
    )

    base = lower_capture_contract_input(
        CaptureContractInputRecord(
            name=name, shape="database_snapshot", replay="exact", max_bytes=4096
        ),
        named=True,
    )
    return base.model_copy(
        update={
            "selection_budget": base.selection_budget.model_copy(update={"max_rows": max_rows}),
            "lifecycle": ArtifactLifecycle(predecessor_digest=predecessor),
        }
    )


def _pinning_type(predicate: str, contract: CaptureContract) -> ClaimType:
    return _claim_type(predicate, {"type": "string"}).model_copy(
        update={
            "evidence_admission_policy": ClaimEvidenceAdmissionPolicy(
                rules=(
                    ClaimEvidenceAdmissionRule(
                        rule_id="orders",
                        claim_roles=("observation",),
                        capture_contracts=(contract.identity.name,),
                        admission="direct",
                        subject_binding="exact_claim_subject",
                    ),
                )
            )
        }
    )


def _author_contract(world: _World, contract: CaptureContract) -> None:
    with world.pb.tx(because="Define the orders capture.", accept="never") as tx:
        tx.add_definitions(CaptureContractInput(kind="capture_contract", capture_contract=contract))
    assert tx.receipt is not None and tx.receipt.proposal_id is not None, tx.receipt
    world.approve(tx.receipt.proposal_id)
    world.pb.refresh()


CONTRACT_PATH = "capture-contracts/acme.orders-v1.json"


def test_release_lineage_moves_owned_pins_and_leaves_literal_values_alone(
    worlds: tuple[_World, _World],
) -> None:
    publisher, consumer = worlds
    first = _contract("acme.orders-v1")
    _author_contract(publisher, first)
    revised = _contract(
        "acme.orders-v1", max_rows=5, predecessor=capture_contract_digest(first).tagged
    )
    _author_contract(publisher, revised)
    local_digest = capture_contract_digest(revised).tagged
    publisher.author(
        _pinning_type("acme.orders.status", revised),
        # A literal value that happens to equal the contract digest is data, not a pin.
        _claim_type("acme.orders.zlimit", {"type": "string", "const": local_digest}),
    )

    release = publisher.build("1.0.0")

    released = release.manifest.digests()[CONTRACT_PATH]
    assert released != local_digest
    status = parse_claim_type(
        release.contents()["claim-types/acme.orders/status.json"],
        path="claim-types/acme.orders/status.json",
    )
    # The rule names the contract by identity, so the release moves no digest in it.
    (rule,) = status.evidence_admission_policy.rules
    assert [item.target for item in rule.capture_contracts] == [revised.identity]
    zlimit = parse_claim_type(
        release.contents()["claim-types/acme.orders/zlimit.json"],
        path="claim-types/acme.orders/zlimit.json",
    )
    assert zlimit.value.members == (local_digest,)
    consumer.add(release)
    for path, content in release.contents().items():
        assert consumer.tree()[path] == content


def test_a_kit_never_replaces_or_retires_a_definition_it_only_carries(
    worlds: tuple[_World, _World],
) -> None:
    publisher, consumer = worlds
    contract = _contract("acme.orders-v1")
    _author_contract(publisher, contract)
    publisher.author(_pinning_type("beta.orders.status", contract))
    acme = publisher.build("1.0.0")
    beta = playbill_api.playbill_kit_build(
        publisher.instance_id,
        KitBuildRequest(kit_id="beta", version="1.0.0", owns=("beta.",)),
    ).bundle
    assert CONTRACT_PATH in beta.manifest.digests()

    consumer.add(acme)
    added = consumer.add(beta)
    assert (CONTRACT_PATH, "unchanged") in {(item.path, item.action) for item in added.plan}

    # A release of beta that carries a different acme contract is refused for that
    # path rather than replacing the definition acme owns.
    revised = _contract("acme.orders-v1", max_rows=9)
    content = render_capture_contract(revised)
    artifacts = tuple(
        item
        if item.path != CONTRACT_PATH
        else KitArtifact(
            path=CONTRACT_PATH, artifact_digest=capture_contract_digest(revised).tagged
        )
        for item in beta.manifest.artifacts
    )
    forged = KitBundle(
        manifest=beta.manifest.model_copy(update={"version": "1.1.0", "artifacts": artifacts}),
        artifacts=tuple(
            item if item.path != CONTRACT_PATH else KitArtifactBytes.of(CONTRACT_PATH, content)
            for item in beta.artifacts
        ),
    )
    refused = consumer.add(forged)
    assert refused.status == "blocked"
    assert "owned by kit acme" in (refused.detail or "")
    (refusal,) = refused.refusals
    assert refusal.code == "cruxible.kit.ownership_conflict"
    assert refusal.our_prefixes == ("beta.",)
    assert refusal.owning_prefix == "acme."
    assert refusal.identity == "CaptureContract:acme.orders-v1"
    assert refusal.owning_kit_id == "acme"
    assert "Remove the" in refusal.repair and "kit acme first (kit remove)" in refusal.repair

    removed = playbill_api.playbill_kit_remove(
        consumer.instance_id, KitRemoveRequest(kit_id="beta")
    )
    assert {item.path for item in removed.plan} == {"claim-types/beta.orders/status.json"}


def test_a_carried_definition_matches_by_content_and_pins_move_to_the_consumers_digest(
    worlds: tuple[_World, _World],
) -> None:
    publisher, consumer = worlds
    first = _contract("acme.orders-v1")
    _author_contract(publisher, first)
    consumer.add(publisher.build("1.0.0"))
    revised = _contract(
        "acme.orders-v1", max_rows=5, predecessor=capture_contract_digest(first).tagged
    )
    _author_contract(publisher, revised)
    consumer.add(publisher.build("1.1.0"))
    consumer_contract = consumer.tree()[CONTRACT_PATH]
    publisher.author(_pinning_type("beta.orders.status", revised))

    beta = publisher.build("1.0.0", owns=("beta.",), kit_id="beta")
    added = consumer.add(beta)

    # The consumer's contract has its own history, so its digest differs from the
    # release's snapshot; content matches, and beta's pin moves to what it holds.
    assert beta.contents()[CONTRACT_PATH] != consumer_contract
    assert (CONTRACT_PATH, "unchanged") in {(item.path, item.action) for item in added.plan}
    status = consumer.claim_type("beta.orders.status")
    held = parse_capture_contract(consumer_contract, path=CONTRACT_PATH)
    # The rule names the contract by identity, which the consumer's own version holds.
    (rule,) = status.evidence_admission_policy.rules
    assert [item.target for item in rule.capture_contracts] == [held.identity]


def test_an_ordinary_document_named_like_a_receipt_does_not_break_kits(
    worlds: tuple[_World, _World],
) -> None:
    publisher, consumer = worlds
    stored = playbill_api.playbill_store_body(
        consumer.instance_id, content_base64=base64.b64encode(b"# notes\n").decode("ascii")
    )
    shell = DocumentShell(
        identity="document:kit-notes",
        document_kind="note",
        title="Notes",
        media_type="text/markdown",
        body_digest=stored.digest,
        governance_scope=("notes",),
        lifecycle=DocumentLifecycle(revision=1),
    )
    proposed = playbill_api.playbill_propose_document(
        consumer.instance_id, shell=shell, proposal_name="kit-notes", accept="never"
    )
    consumer.activate(proposed.proposal["admission"]["proposal_id"])

    assert _installed(playbill_api.playbill_kit_status(consumer.instance_id)) == ()
    publisher.author(_claim_type(SEATS, {"type": "integer"}))
    consumer.add(publisher.build("1.0.0"))
    assert [
        kit.kit_id for kit in _installed(playbill_api.playbill_kit_status(consumer.instance_id))
    ] == ["acme"]


@pytest.mark.parametrize(
    "path",
    [
        "claim-types/../../victim.json",
        "claim-types/acme/../../../victim.json",
        "claim-types//acme.json",
        "claim-types/./acme.json",
        "claim-types\\acme.json",
        "governance/approval-policy.json",
    ],
)
def test_a_kit_path_must_be_a_canonical_path_inside_a_kit_family(path: str) -> None:
    with pytest.raises(ValueError):
        KitArtifact(path=path, artifact_digest="sha256:" + "a" * 64)
    with pytest.raises(ValueError):
        KitArtifactBytes.of(path, b"{}\n")


def _query(name: str, predicates: tuple[str, ...]) -> QueryDefinitionInput:
    return QueryDefinitionInput(
        kind="query_definition",
        query_definition=QueryDefinitionSpec(
            identity=ArtifactIdentity(kind="QueryDefinition", name=name),
            description="Accounts with their seats and plan.",
            entry=QueryEntry(binding="item", subject_kinds=("acme.account",)),
            result_binding="item",
            result_shape="subject",
            result_cardinality="many",
            dedupe="subject",
            projection=QueryProjection(
                fields=tuple(
                    QueryProjectionField(
                        name=predicate.rpartition(".")[2],
                        value=QueryClaimValueRef(binding="item", predicate=predicate),
                    )
                    for predicate in predicates
                )
            ),
            evaluation_policy=QueryEvaluationPolicy(
                visible_verdicts=("supported",),
                visible_currency=("current",),
                conflict_behavior="surface_conflicts",
            ),
            default_budgets=QueryBudgets(max_results=100, max_traversal_depth=0),
            maximum_budgets=QueryBudgets(max_results=1000, max_traversal_depth=0),
        ),
    )


def _author_query(world: _World, definition: QueryDefinitionInput) -> None:
    with world.pb.tx(because="Read accounts.", accept="never") as tx:
        tx.add_definitions(definition)
    assert tx.receipt is not None and tx.receipt.proposal_id is not None, tx.receipt
    world.approve(tx.receipt.proposal_id)
    world.pb.refresh()


def _digest_fields(
    model: type[BaseModel],
    prefix: tuple[str, ...] = (),
    seen: frozenset[type[BaseModel]] = frozenset(),
) -> set[tuple[str, ...]]:
    """Every *_digest field path; a model already on the path is not re-entered."""

    found: set[tuple[str, ...]] = set()
    if model in seen:
        return found
    for name, field in model.model_fields.items():
        path = (*prefix, name)
        if name.endswith(("_digest", "_digests")) and name != "predecessor_digest":
            found.add(path)
        stack = [field.annotation]
        while stack:
            annotation = stack.pop()
            if isinstance(annotation, type) and issubclass(annotation, BaseModel):
                found |= _digest_fields(annotation, path, seen | {model})
            stack.extend(typing.get_args(annotation))
    return found


@pytest.mark.parametrize(
    ("prefix", "model"),
    [
        ("capture-contracts/", CaptureContract),
        ("claim-types/", ClaimType),
        ("query-definitions/", QueryDefinition),
    ],
)
def test_the_reference_table_names_every_digest_field_of_each_kit_family(
    prefix: str, model: type[BaseModel]
) -> None:
    table = {tuple(s for s in steps if not s.startswith("*")) for steps in REFERENCE_FIELDS[prefix]}
    if prefix == "capture-contracts/":
        from cruxible_client.contracts.captures import CaptureContractV1

        assert table == _digest_fields(model) | _digest_fields(CaptureContractV1)
    else:
        assert table == _digest_fields(model)


@pytest.mark.parametrize(
    ("prefix", "model"), [("claims/", ClaimArtifact), ("documents/", DocumentShell)]
)
def test_state_reference_fields_are_real_digest_fields(prefix: str, model: type[BaseModel]) -> None:
    # Claims and Documents also hold content digests, which are never references.
    table = {tuple(s for s in steps if not s.startswith("*")) for steps in REFERENCE_FIELDS[prefix]}
    assert table <= _digest_fields(model)


# test_policy_and_interface_references_are_their_pins_alone was deleted:
# "source-acquisition-policies/" and "provider-interfaces/" are no longer
# REFERENCE_FIELDS prefixes (SourceAcquisitionPolicy and ProviderInterface
# are removed nouns, cut clean per ruling C13; acquisition is now inline
# data on a Procedure/Line, never a separately pinned artifact).


def test_a_kit_install_and_removal_preview_by_default_and_write_nothing(
    worlds: tuple[_World, _World], tmp_path: Path
) -> None:
    """R12: a kit change is derived across many artifacts, so it previews first."""

    from cruxible_core.errors import ChangeRefusedError
    from tests.support.store_snapshot import assert_writes_nothing

    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}), _claim_type(PLAN, {"type": "string"}))
    release = publisher.build("1.0.0")
    get_playbill_manager().consumer_runner.close()

    def settle_background() -> None:
        # Advisory ref refreshes from earlier writes finish before comparing.
        for world in (publisher, consumer):
            get_playbill_manager().get(world.instance_id).settled_workspace_advertisement()
        consumer.tree()

    preview = assert_writes_nothing(
        [tmp_path],
        lambda: playbill_api.playbill_kit_add(
            consumer.instance_id, KitAddRequest(bundle=release, source="test")
        ),
        warm=settle_background,
    )

    assert preview.status == "would_propose" and preview.proposal_id is None
    assert preview.coordinate is not None
    assert {item.action for item in preview.plan} == {"add"}
    committed = playbill_api.playbill_kit_add(
        consumer.instance_id,
        KitAddRequest(bundle=release, source="test", dry_run=False, at=preview.coordinate.git_oid),
    )
    consumer.settle(committed)
    # The head moved under the preview's coordinate: a commit pinned to it refuses.
    with pytest.raises(ChangeRefusedError) as moved:
        playbill_api.playbill_kit_add(
            consumer.instance_id,
            KitAddRequest(
                bundle=release, source="test", dry_run=False, at=preview.coordinate.git_oid
            ),
        )
    assert moved.value.error_code == "cruxible.preview.state_moved"

    removal = assert_writes_nothing(
        [tmp_path],
        lambda: playbill_api.playbill_kit_remove(
            consumer.instance_id, KitRemoveRequest(kit_id="acme")
        ),
        warm=settle_background,
    )
    assert removal.status == "would_propose" and removal.proposal_id is None
    assert {item.action for item in removal.plan} == {"retire"}
    # Said before it is committed: a removed kit cannot come back in this release.
    assert removal.detail == (
        "one-way: the definitions this removal retires cannot be added back in this release"
    )
    assert [
        kit.kit_id for kit in _installed(playbill_api.playbill_kit_status(consumer.instance_id))
    ] == ["acme"]


def test_a_kit_carries_its_subject_kinds_and_their_keys(
    worlds: tuple[_World, _World],
) -> None:
    """Kits carry SubjectKinds like other definitions (review: kit gap).

    A kit's kind arrives declared with its key ClaimType, so a consumer creates
    its Subjects by key at once; a kit upgrade succeeds the declaration, and the
    kit's status reads it like any other owned artifact.
    """

    from cruxible_client.contracts.subject_kinds import parse_subject_kind, subject_kind_path
    from tests.core_support._subject_kind_support import bare_slug_claim_type

    publisher, consumer = worlds
    with publisher.pb.tx(because="Name accounts by their slug.", accept="never") as tx:
        tx.add_definitions(
            ClaimTypeInput(kind="claim_type", claim_type=bare_slug_claim_type("acme.account")),
            SubjectKindInput(
                kind="subject_kind",
                name="acme.account",
                keys=("acme.account.slug",),
                uniqueness="unique",
            ),
        )
    assert tx.receipt is not None and tx.receipt.proposal_id is not None, tx.receipt
    publisher.approve(tx.receipt.proposal_id)
    publisher.pb.refresh()
    bundle = publisher.build("1.0.0")
    assert subject_kind_path("acme.account") in {item.path for item in bundle.manifest.artifacts}

    consumer.add(bundle)
    path = subject_kind_path("acme.account")
    declared = parse_subject_kind(consumer.tree()[path], path=path)
    assert declared.keys == ("acme.account.slug",) and declared.unique
    with consumer.pb.tx(because="Acme is an account.", accept="never") as creating:
        creating.add_definitions(
            SubjectInput(kind="subject", subject_kind="acme.account", key="Acme Corp")
        )
    assert creating.receipt is not None and creating.receipt.proposal_id is not None
    consumer.approve(creating.receipt.proposal_id)
    assert "subjects/acme.account/acme-corp.json" in consumer.tree()

    # The publisher makes the kind a hint; the upgrade carries the successor.
    with publisher.pb.tx(because="Two accounts may share a slug.", accept="never") as succeed:
        succeed.add_definitions(
            SubjectKindInput(
                kind="subject_kind",
                name="acme.account",
                keys=("acme.account.slug",),
                uniqueness="hint",
            )
        )
    assert succeed.receipt is not None and succeed.receipt.proposal_id is not None
    publisher.approve(succeed.receipt.proposal_id)
    publisher.pb.refresh()
    upgraded = consumer.add(publisher.build("1.1.0"))
    assert upgraded.status in {"accepted", "proposed"}, upgraded
    declared = parse_subject_kind(consumer.tree()[path], path=path)
    assert not declared.unique
    (status,) = _installed(playbill_api.playbill_kit_status(consumer.instance_id))
    assert status.drifted == ()


def test_orient_and_get_name_the_kit_that_owns_each_claim_type_and_subject_kind(
    worlds: tuple[_World, _World],
) -> None:
    """The owning kit is its receipt's: a consumer's own definitions name none."""

    from cruxible_client.contracts.get_reads import GetRequest
    from tests.core_support._subject_kind_support import bare_slug_claim_type

    publisher, consumer = worlds
    with publisher.pb.tx(because="Name accounts by their slug.", accept="never") as tx:
        tx.add_definitions(
            ClaimTypeInput(kind="claim_type", claim_type=bare_slug_claim_type("acme.account")),
            ClaimTypeInput(kind="claim_type", claim_type=_claim_type(SEATS, {"type": "integer"})),
            SubjectKindInput(
                kind="subject_kind",
                name="acme.account",
                keys=("acme.account.slug",),
                uniqueness="unique",
            ),
        )
    assert tx.receipt is not None and tx.receipt.proposal_id is not None, tx.receipt
    publisher.approve(tx.receipt.proposal_id)
    publisher.pb.refresh()
    consumer.add(publisher.build("1.0.0"))
    consumer.author(_claim_type(UNOWNED, {"type": "boolean"}))

    claim_types = playbill_api.playbill_orient(consumer.instance_id, section="claim_types")
    owners = {row.predicate: row.kit for row in claim_types.claim_types or ()}
    assert owners["acme.account.slug"] == "acme"
    assert owners[SEATS] == "acme"
    assert owners[UNOWNED] is None
    unowned = next(row for row in claim_types.claim_types or () if row.predicate == UNOWNED)
    assert "kit" not in unowned.model_dump(mode="json")
    kinds = playbill_api.playbill_orient(consumer.instance_id, section="subject_kinds")
    assert {row.kind: row.kit for row in kinds.subject_kinds or ()}["acme.account"] == "acme"
    # query names the same owners: ClaimType rows under select, SubjectKind rows always.
    from cruxible_client.contracts.compact_query import QueryRequest

    def listed(kind: str, **fields: typing.Any) -> dict[str, typing.Any]:
        rows = playbill_api.playbill_query(
            consumer.instance_id, request=QueryRequest(kind=kind, **fields)
        ).rows
        return {str(row.get("predicate", row.get("kind"))): row.get("kit") for row in rows}

    queried = listed("ClaimType", select=("predicate", "kit"))
    assert (queried[SEATS], queried[UNOWNED]) == ("acme", None)
    assert listed("SubjectKind")["acme.account"] == "acme"
    owned = listed("ClaimType", where=({"field": "kit", "eq": "acme"},), select=("predicate",))
    assert SEATS in owned and UNOWNED not in owned

    def card(ref: str) -> typing.Any:
        return playbill_api.playbill_get(consumer.instance_id, request=GetRequest(ref=ref)).card

    assert card(f"ClaimType:{SEATS}").kit == "acme"
    assert card(f"ClaimType:{UNOWNED}").kit is None
    assert card("SubjectKind:acme.account").kit == "acme"

    # Removing the kit retires what it installed; nothing names it any more.
    consumer.settle(
        playbill_api.playbill_kit_remove(
            consumer.instance_id, KitRemoveRequest(kit_id="acme", dry_run=False)
        )
    )
    assert card(f"ClaimType:{SEATS}").kit is None


def test_a_release_with_inert_files_installs_as_the_same_release(
    worlds: tuple[_World, _World], tmp_path: Path
) -> None:
    from cruxible_client.contracts.kits import KitFileBytes, kit_file_entry

    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}))
    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = publisher.http  # type: ignore[assignment]
    built = transport.build_kit(
        publisher.instance_id,
        KitBuildRequest(kit_id="acme", version="1.0.0", owns=("acme.",)),
    )
    readme = b"# acme\n"
    documented = built.bundle.model_copy(
        update={
            "manifest": built.bundle.manifest.model_copy(
                update={"files": (kit_file_entry("README.md", readme),)}
            ),
            "files": (KitFileBytes.of("README.md", readme),),
        }
    )
    directory = tmp_path / "acme-1.0.0"
    write_kit_directory(documented, directory)
    read_back = read_kit_directory(directory)
    assert read_back.file_contents() == {"README.md": readme}
    assert read_back.manifest.content_digest == built.bundle.manifest.content_digest

    proposed = transport.add_kit(
        consumer.instance_id,
        KitAddRequest(bundle=read_back, source=directory.name, dry_run=False),
    )
    consumer.settle(proposed)
    (installed,) = _installed(transport.kit_status(consumer.instance_id))
    assert installed.content_digest == built.bundle.manifest.content_digest


# test_a_kit_carries_a_named_policy_without_pinning_its_versions was deleted:
# the named-reference form it tested (Procedure.acquisition_policy = <name>,
# no pin) is gone along with SourceAcquisitionPolicy -- acquisition is now
# inline LineAcquisitionRule data on the Procedure/Line itself (ruling C12).


# -- the kit's automation template (D-R48) ---------------------------------------------


def _template(*members: dict[str, object]) -> str:
    return json.dumps({"kind": "change_set", "members": list(members)}, indent=1) + "\n"


_START = {"kind": "runbook", "name": "acme.start", "steps": [{"action": "evidence.sweep"}]}
_START_DAILY = {
    "kind": "trigger",
    "name": "acme.start-daily",
    "runbook_name": "acme.start",
    "schedule": {"kind": "cron", "expression": "0 6 * * *"},
}


def _build_with_template(world: _World, content: str, path: str = "automation.json") -> KitBundle:
    from cruxible_client.contracts.kits import KitAutomationTemplate

    return playbill_api.playbill_kit_build(
        world.instance_id,
        KitBuildRequest(
            kit_id="acme",
            version="1.0.0",
            owns=("acme.",),
            automation_template=KitAutomationTemplate(path=path, content=content),
        ),
    ).bundle


def test_a_checked_automation_template_is_named_and_carried_never_installed(
    worlds: tuple[_World, _World], tmp_path: Path
) -> None:
    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}))
    plain = publisher.build("1.0.0")
    head = get_playbill_manager().get(publisher.instance_id).accepted_coordinate()
    content = _template(_START, _START_DAILY)

    bundle = _build_with_template(publisher, content)

    # The check is a preview: nothing landed or waits on the publisher.
    instance = get_playbill_manager().get(publisher.instance_id)
    assert instance.accepted_coordinate() == head
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.proposals.proposals import AuthenticatedActor

    pending = AuthoringIntentCoordinator.for_instance(instance).list_pending(
        actor=AuthenticatedActor(actor_id="operator")
    )
    assert pending.intents == ()
    manifest = bundle.manifest
    assert manifest.automation_template == "automation.json"
    assert [(item.path, item.role) for item in manifest.files] == [("automation.json", "reference")]
    assert bundle.file_contents() == {"automation.json": content.encode()}
    # An inert file: the release identity is the template-free build's.
    assert manifest.content_digest == plain.manifest.content_digest
    assert bundle.contents() == plain.contents()

    directory = tmp_path / "acme-1.0.0"
    write_kit_directory(bundle, directory)
    assert (directory / "automation.json").read_text() == content
    read_back = read_kit_directory(directory)
    assert read_back.manifest.automation_template == "automation.json"

    preview = _kit_preview(consumer, KitAddRequest(bundle=read_back, source="test"))
    assert preview.automation_template == "automation.json"
    installed = consumer.add(read_back)
    assert installed.automation_template == "automation.json"
    paths = set(consumer.tree())
    assert "runbooks/acme.start.json" not in paths
    assert not any(
        path.startswith(("triggers/", "lines/", "runbooks/")) and "acme." in path for path in paths
    )
    assert not any("acme.start" in item.path for item in installed.plan)


@pytest.mark.parametrize(
    ("members", "first"),
    [
        # Drift: the start Runbook names a Line the kit's instance does not hold.
        (
            ({"kind": "runbook", "name": "acme.start", "steps": [{"line": "acme.gone"}]},),
            "cruxible.authoring.runbook_line_missing",
        ),
        # A shape the current core no longer accepts.
        (
            (
                {
                    "kind": "procedure_mandate",
                    "name": "acme.old",
                    "procedure_name": "acme.triage",
                    "grants": "propose",
                    "namespace": ["claims"],
                    "valid_from": "NOW",
                    "expires_at": "EXPIRES",
                },
            ),
            "cruxible.authoring.input_invalid",
        ),
    ],
)
def test_a_template_that_does_not_author_refuses_the_build_naming_it(
    worlds: tuple[_World, _World], members: tuple[dict[str, object], ...], first: str
) -> None:
    from cruxible_core.errors import RequestRefusedError

    publisher, _consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}))
    head = get_playbill_manager().get(publisher.instance_id).accepted_coordinate()

    with pytest.raises(RequestRefusedError) as refused:
        _build_with_template(publisher, _template(*members), path="automation/start.json")

    assert refused.value.error_code == "cruxible.kit.automation_template_invalid"
    assert "automation/start.json" in str(refused.value)
    assert first in str(refused.value)
    assert get_playbill_manager().get(publisher.instance_id).accepted_coordinate() == head


def _author_as(instance: typing.Any, payload: typing.Any, *, actor_id: str, name: str) -> None:
    """Lower one authoring input at the head and accept what it changes, as ``actor_id``."""

    from cruxible_client.contracts.authoring.inputs import lower_authoring_input
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.authoring.lowering import lower_authoring
    from cruxible_core.proposals.proposals import AuthenticatedActor
    from tests.core_support._identity_support import accept_tree

    coordinator = AuthoringIntentCoordinator.for_instance(instance)
    intent = coordinator.create(
        actor=AuthenticatedActor(actor_id=actor_id),
        payload=lower_authoring_input(payload),
        canonical_timestamp="2026-11-07T11:00:00.000000Z",
    ).intent
    changed = dict(lower_authoring(instance, intent=intent, actor_id=actor_id).changed_members)
    if changed:
        accept_tree(instance, changed, name=name, actor_id=actor_id)


def test_a_template_naming_a_publisher_local_line_the_kit_does_not_export_refuses(
    worlds: tuple[_World, _World],
) -> None:
    """D-R48 fix round F3: the check validates the exported closure, never the publisher's
    other local definitions.

    ``triage-hourly`` is a real, live Line on the publisher -- just not one the kit
    exports (Lines are never kit content). A template whose Runbook names it must
    refuse exactly as a fresh adopter's build would, not pass because the
    publisher happens to hold a Line of that name for its own operational use.
    """

    from cruxible_client.contracts.authoring.inputs import LineInput, ProcedureInput
    from cruxible_core.errors import RequestRefusedError
    from tests.core_support._identity_support import accept_tree
    from tests.support.operation_world import (
        build_files,
        contract_files,
        operation_build,
        slotted_spec,
    )

    publisher, _consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}))
    instance = get_playbill_manager().get(publisher.instance_id)
    accept_tree(
        instance,
        {**contract_files(), **build_files(operation_build())},
        name="local-operations",
        actor_id="operator",
    )
    _author_as(
        instance,
        ProcedureInput(kind="procedure", spec=slotted_spec(name="acme.compute")),
        actor_id="operator",
        name="local-procedure",
    )
    _author_as(
        instance,
        LineInput.model_validate(
            {
                "kind": "line",
                "name": "triage-hourly",
                "procedure_name": "acme.compute",
                "bindings": {},
                "acquisition": {},
                "findings": {},
                "parameters": {"value": 1},
                "max_authority": "observe",
                "occurrence_epoch": 1,
            }
        ),
        actor_id="operator",
        name="local-line",
    )
    head = instance.accepted_coordinate()

    content = _template(
        {"kind": "runbook", "name": "acme.start", "steps": [{"line": "triage-hourly"}]}
    )
    with pytest.raises(RequestRefusedError) as refused:
        _build_with_template(publisher, content)

    assert refused.value.error_code == "cruxible.kit.automation_template_invalid"
    assert "cruxible.authoring.runbook_line_missing" in str(refused.value)
    assert get_playbill_manager().get(publisher.instance_id).accepted_coordinate() == head
    assert get_playbill_manager().get(publisher.instance_id).accepted_coordinate() == head


def _bundled_local_call_provider(
    tmp_path: Path,
    instance: typing.Any,
    checkout: typing.Any,
    *,
    name: str = "kit-call",
    refusal: str | None = None,
) -> typing.Any:
    """A real wheel for ``name``'s ``local.increment`` operation, staged for ``KitBuildRequest``.

    ``refusal`` (a ``name@N`` Contract ref), when given, is declared on every
    operation the package registers (D-R48 review fix round 3, F1): the one
    kind of Contract a bundled operation pins that nothing else in the owned
    tree ever pins (only the Provider's own registration does), so a kit's
    export must sweep it on its own.
    """

    import hashlib

    from cruxible_client.contracts.kits import KitBuildProvider
    from cruxible_client.contracts.provider_installation import ProviderWheelObject
    from tests.support.provider_installation import build_local_call

    wheel, lock = build_local_call(tmp_path, checkout.repository, name=name, refusal=refusal)
    runtime = next(checkout.wheels.glob("cruxible_provider_runtime-*.whl"))

    def staged_digest(path: Path) -> str:
        content = path.read_bytes()
        digest = "sha256:" + hashlib.sha256(content).hexdigest()
        instance.body_store().store(content)
        return digest

    def staged_wheel(path: Path) -> ProviderWheelObject:
        return ProviderWheelObject(filename=path.name, digest=staged_digest(path))

    wheel_object = staged_wheel(wheel)
    lock_digest = staged_digest(lock)
    runtime_object = staged_wheel(runtime)
    return KitBuildProvider(
        wheel=wheel_object,
        lock_digest=lock_digest,
        dependencies=(runtime_object,),
    )


def test_a_template_binding_a_bundled_provider_operation_builds(
    worlds: tuple[_World, _World], tmp_path: Path, provider_checkout: typing.Any
) -> None:
    """D-R48 review fix round 2, R2: the check seeds the bundle's own validated
    provider packages' operations, so a Line binding ``name#operation`` of a
    bundled build authors -- never a publisher-local build's.
    """

    from cruxible_client.contracts.authoring.inputs import ProcedureInput
    from cruxible_client.contracts.kits import KitAutomationTemplate
    from cruxible_client.contracts.procedures.authored import CallStep
    from tests.core_support._identity_support import accept_tree
    from tests.support.procedures import procedure_limits, procedure_spec
    from tests.support.provider_installation import (
        LOCAL_CALL_SLOT,
        local_call_capability_files,
        local_call_contract_files,
    )

    publisher, _consumer = worlds
    instance = get_playbill_manager().get(publisher.instance_id)
    accept_tree(
        instance,
        {**local_call_contract_files(), **local_call_capability_files()},
        name="local-call-contract",
        actor_id="operator",
    )
    _author_as(
        instance,
        ProcedureInput(
            kind="procedure",
            spec=procedure_spec(
                procedure="acme.increment",
                params={"n": "int"},
                output={"n": "int"},
                slots={"increment": LOCAL_CALL_SLOT},
                steps=[
                    CallStep(
                        call="result",
                        slot="increment",
                        input={"n": {"$ref": "param", "path": ["n"]}},
                    )
                ],
                returns="result",
                hard_caps=procedure_limits(wall_clock="PT30S", provider_calls=1),
            ),
        ),
        actor_id="operator",
        name="acme-increment-procedure",
    )
    provider = _bundled_local_call_provider(tmp_path, instance, provider_checkout)
    content = _template(
        {
            "kind": "line",
            "name": "acme.increment-run",
            "procedure_name": "acme.increment",
            "bindings": {"increment": "kit-call#local.increment"},
            "acquisition": {},
            "findings": {},
            "parameters": {"n": 1},
            "max_authority": "observe",
            "occurrence_epoch": 1,
        }
    )
    head = instance.accepted_coordinate()

    bundle = playbill_api.playbill_kit_build(
        publisher.instance_id,
        KitBuildRequest(
            kit_id="acme",
            version="1.0.0",
            owns=("acme.",),
            providers=(provider,),
            automation_template=KitAutomationTemplate(path="automation.json", content=content),
        ),
    ).bundle

    assert bundle.manifest.automation_template == "automation.json"
    assert instance.accepted_coordinate() == head


@pytest.mark.parametrize("preaccept", [False, True])
def test_a_bundled_providers_own_contracts_are_never_exported_and_install_needs_none(
    worlds: tuple[_World, _World], tmp_path: Path, provider_checkout: typing.Any, preaccept: bool
) -> None:
    """A bundled package carries its own operation Contracts (registration
    schema 3), refusal Contracts included: ``build_kit`` exports none of them
    on the package's account, and ``kit add`` installs the provider with no
    prerequisite Contract change.

    ``other.declined`` is outside ``acme.`` and nothing the kit owns pins it,
    so it is not in the export even though the publisher holds it; the
    consumer installs the provider whether or not it holds the Contract.
    """

    from cruxible_client.contracts.authoring.inputs import ProcedureInput
    from cruxible_client.contracts.procedures.authored import CallStep
    from cruxible_client.contracts.shapes import (
        Contract,
        contract_digest,
        contract_path,
        render_contract,
    )
    from tests.core_support._identity_support import accept_tree
    from tests.support.procedures import procedure_limits, procedure_spec
    from tests.support.provider_installation import (
        LOCAL_CALL_SLOT,
        OTHER_DECLINED_REF,
        local_call_capability_files,
        local_call_contract_files,
    )

    # A refusal Contract that pins a nested version with a predecessor: none of
    # the three is exported for the package.
    leaf1 = Contract.model_validate({"name": "other.detail", "version": 1, "fields": {}})
    leaf2 = Contract.model_validate(
        {
            "name": "other.detail",
            "version": 2,
            "predecessor_digest": contract_digest(leaf1).tagged,
            "fields": {},
        }
    )
    declined = Contract.model_validate(
        {
            "name": "other.declined",
            "version": 1,
            "fields": {
                "detail": {
                    "type": {
                        "kind": "contract",
                        "contract": leaf2.ref.model_copy(
                            update={"digest": contract_digest(leaf2).tagged}
                        ).model_dump(mode="json"),
                    }
                }
            },
        }
    )
    refusal_files = {
        contract_path(contract.name, contract.version): render_contract(contract)
        for contract in (leaf1, leaf2, declined)
    }
    publisher, consumer = worlds
    instance = get_playbill_manager().get(publisher.instance_id)
    accept_tree(
        instance,
        {**local_call_contract_files(), **local_call_capability_files()},
        name="local-call-contract",
        actor_id="operator",
    )
    accept_tree(
        instance,
        refusal_files,
        name="other-declined-contract",
        actor_id="operator",
    )
    _author_as(
        instance,
        ProcedureInput(
            kind="procedure",
            spec=procedure_spec(
                procedure="acme.increment",
                params={"n": "int"},
                output={"n": "int"},
                slots={"increment": LOCAL_CALL_SLOT},
                steps=[
                    CallStep(
                        call="result",
                        slot="increment",
                        input={"n": {"$ref": "param", "path": ["n"]}},
                    )
                ],
                returns="result",
                hard_caps=procedure_limits(wall_clock="PT30S", provider_calls=1),
            ),
        ),
        actor_id="operator",
        name="acme-increment-procedure",
    )
    provider = _bundled_local_call_provider(
        tmp_path, instance, provider_checkout, refusal=OTHER_DECLINED_REF
    )
    head = instance.accepted_coordinate()

    result = playbill_api.playbill_kit_build(
        publisher.instance_id,
        KitBuildRequest(
            kit_id="acme",
            version="1.0.0",
            owns=("acme.",),  # never widened to include "other."
            providers=(provider,),
        ),
    )
    bundle = result.bundle
    assert instance.accepted_coordinate() == head
    assert bundle.manifest.owns == ("acme.",)
    refusal_path = "contracts/other.declined/v1.json"
    assert not set(refusal_files) & set(bundle.contents())

    consumer_instance = get_playbill_manager().get(consumer.instance_id)
    if preaccept:
        accept_tree(
            consumer_instance,
            local_call_contract_files(),
            name="local-call-contract",
            actor_id="operator",
        )
        accept_tree(
            consumer_instance,
            refusal_files,
            name="other-declined-contract",
            actor_id="operator",
        )
    for item in bundle.provider_files:
        consumer_instance.body_store().store(item.content)
    staged = bundle.model_copy(update={"provider_files": ()})

    added = consumer.add(staged)
    assert added.status == "accepted", added

    tree = consumer.tree()
    # Present exactly when the consumer held it already: the kit never adds it.
    assert (refusal_path in tree) == preaccept
    assert any(path.startswith("providers/kit-call/") for path in tree)


def test_a_bundled_provider_never_carries_an_instance_contract_of_the_same_name(
    worlds: tuple[_World, _World], tmp_path: Path, provider_checkout: typing.Any
) -> None:
    """The publisher holds a ``local.increment.value@1`` whose bytes differ from
    the copy the bundled package carries. Nothing the kit owns pins it, so the
    bundle holds only ``acme.value``, and it previews and commits on a consumer
    holding yet another ``local.increment.value@1``, which it leaves as it is.
    """

    from cruxible_client.contracts.kits import KitAddRequest
    from cruxible_client.contracts.shapes import Contract, contract_path, render_contract
    from tests.core_support._identity_support import accept_tree

    def contract(name: str, fields: dict[str, typing.Any]) -> dict[str, bytes]:
        item = Contract.model_validate({"name": name, "version": 1, "fields": fields})
        return {contract_path(item.name, item.version): render_contract(item)}

    publisher, consumer = worlds
    instance = get_playbill_manager().get(publisher.instance_id)
    accept_tree(
        instance,
        {
            **contract("local.increment.value", {"n": {"type": "string"}}),
            **contract("acme.value", {}),
        },
        name="publisher-contracts",
        actor_id="operator",
    )
    provider = _bundled_local_call_provider(tmp_path, instance, provider_checkout)
    bundle = playbill_api.playbill_kit_build(
        publisher.instance_id,
        KitBuildRequest(kit_id="acme", version="1.0.0", owns=("acme.",), providers=(provider,)),
    ).bundle
    assert sorted(path for path in bundle.contents() if path.startswith("contracts/")) == [
        "contracts/acme.value/v1.json"
    ]

    consumer_instance = get_playbill_manager().get(consumer.instance_id)
    held = contract("local.increment.value", {"n": {"type": "int"}})
    accept_tree(consumer_instance, held, name="consumer-contract", actor_id="operator")
    for item in bundle.provider_files:
        consumer_instance.body_store().store(item.content)
    staged = bundle.model_copy(update={"provider_files": ()})
    preview = _kit_preview(consumer, KitAddRequest(bundle=staged, source="test", dry_run=True))
    assert preview.status == "would_propose", preview
    added = consumer.add(staged)
    assert added.status == "accepted", added
    tree = consumer.tree()
    assert held.items() <= tree.items()
    assert "contracts/acme.value/v1.json" in tree
    assert any(path.startswith("providers/kit-call/") for path in tree)


def test_a_template_binding_a_publisher_local_provider_not_in_the_bundle_refuses(
    worlds: tuple[_World, _World], tmp_path: Path, provider_checkout: typing.Any
) -> None:
    """The same template, but ``kit-call`` is installed live on the publisher
    and NOT named in ``request.providers``: a fresh adopter's throwaway
    closure never seeds it (a Provider is never kit content, and the check
    reads only ``request.providers``, never the publisher's own installed
    builds), so the build refuses exactly as it would for them -- never
    because the publisher happens to run it locally.
    """

    from cruxible_client.contracts.authoring.inputs import ProcedureInput
    from cruxible_client.contracts.kits import KitAutomationTemplate
    from cruxible_client.contracts.procedures.authored import CallStep
    from cruxible_client.transport.http import CruxibleClient
    from cruxible_core.cli.provider_wheels import install_provider_wheel
    from cruxible_core.errors import RequestRefusedError
    from tests.core_support._identity_support import accept_tree
    from tests.support.procedures import procedure_limits, procedure_spec
    from tests.support.provider_installation import (
        LOCAL_CALL_SLOT,
        build_local_call,
        local_call_capability_files,
        local_call_contract_files,
    )

    publisher, _consumer = worlds
    instance = get_playbill_manager().get(publisher.instance_id)
    accept_tree(
        instance,
        {**local_call_contract_files(), **local_call_capability_files()},
        name="local-call-contract",
        actor_id="operator",
    )
    _author_as(
        instance,
        ProcedureInput(
            kind="procedure",
            spec=procedure_spec(
                procedure="acme.increment",
                params={"n": "int"},
                output={"n": "int"},
                slots={"increment": LOCAL_CALL_SLOT},
                steps=[
                    CallStep(
                        call="result",
                        slot="increment",
                        input={"n": {"$ref": "param", "path": ["n"]}},
                    )
                ],
                returns="result",
                hard_caps=procedure_limits(wall_clock="PT30S", provider_calls=1),
            ),
        ),
        actor_id="operator",
        name="acme-increment-procedure",
    )
    # A real, live install on the publisher -- not staged, not bundled, and
    # never passed to ``request.providers``. A check that fell back to the
    # publisher's own installed builds would wrongly resolve the binding.
    wheel, lock = build_local_call(tmp_path, provider_checkout.repository, name="kit-call")
    runtime = next(provider_checkout.wheels.glob("cruxible_provider_runtime-*.whl"))
    client = CruxibleClient(base_url="http://cruxible")
    client._client = publisher.http  # type: ignore[assignment]
    result = install_provider_wheel(
        client, publisher.instance_id, wheel=wheel, lock=lock, dependency_wheels=(runtime,)
    )
    assert result.registered, result
    content = _template(
        {
            "kind": "line",
            "name": "acme.increment-run",
            "procedure_name": "acme.increment",
            "bindings": {"increment": "kit-call#local.increment"},
            "acquisition": {},
            "findings": {},
            "parameters": {"n": 1},
            "max_authority": "observe",
            "occurrence_epoch": 1,
        }
    )
    head = instance.accepted_coordinate()

    with pytest.raises(RequestRefusedError) as refused:
        playbill_api.playbill_kit_build(
            publisher.instance_id,
            KitBuildRequest(
                kit_id="acme",
                version="1.0.0",
                owns=("acme.",),
                automation_template=KitAutomationTemplate(path="automation.json", content=content),
            ),
        )

    # Binding resolution refuses directly (``resolve_slot_bindings``), not
    # wrapped as ``cruxible.kit.automation_template_invalid`` -- the same code
    # a fresh adopter's real ``kit add`` would see for this same Line.
    assert refused.value.error_code == "cruxible.line.binding_unavailable"
    assert instance.accepted_coordinate() == head


def test_a_template_that_is_not_one_change_set_refuses_the_build(
    worlds: tuple[_World, _World],
) -> None:
    from cruxible_core.errors import RequestRefusedError

    publisher, _consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}))
    for content, said in (
        ("{not json", "not JSON"),
        (json.dumps(_START), "one change_set"),
    ):
        with pytest.raises(RequestRefusedError, match=said) as refused:
            _build_with_template(publisher, content)
        assert refused.value.error_code == "cruxible.kit.automation_template_invalid"


def test_a_manifest_names_only_a_template_it_lists_as_a_file() -> None:
    from cruxible_client.contracts.kits import KitManifest, kit_file_entry

    with pytest.raises(ValueError, match="not one of the kit's files"):
        KitManifest(
            kit_id="acme",
            version="1.0.0",
            owns=("acme.",),
            artifacts=(),
            automation_template="automation.json",
        )
    listed = KitManifest(
        kit_id="acme",
        version="1.0.0",
        owns=("acme.",),
        artifacts=(),
        files=(kit_file_entry("automation.json", b"{}"),),
        automation_template="automation.json",
    )
    bare = KitManifest(kit_id="acme", version="1.0.0", owns=("acme.",), artifacts=())
    assert listed.content_digest == bare.content_digest
    assert "automation_template" not in bare.model_dump(mode="json")


def test_a_kit_commit_below_graph_write_proposes_and_does_not_activate(
    worlds: tuple[_World, _World],
) -> None:
    """Round 3: kit add is a governed_write operation, and it activated whatever the
    approval policy let through. A request whose tier may not activate (an MCP server
    under CRUXIBLE_MODE=governed_write) now leaves it proposed and says who lands it."""

    from cruxible_core.runtime.permissions import PermissionMode, request_permission_scope

    publisher, consumer = worlds
    publisher.author(_claim_type(PLAN, {"type": "string"}))
    release = publisher.build("1.0.0")
    before = consumer.tree()

    with request_permission_scope(PermissionMode.GOVERNED_WRITE):
        capped = playbill_api.playbill_kit_add(
            consumer.instance_id, KitAddRequest(bundle=release, source="test", dry_run=False)
        )

    assert capped.status == "proposed", capped.detail
    assert capped.proposal_id is not None
    assert capped.detail is not None
    assert f"someone at graph_write activates proposal {capped.proposal_id}" in capped.detail
    assert consumer.tree() == before
    activated = playbill_api.playbill_activate(consumer.instance_id, capped.proposal_id)
    assert activated.status == "accepted"  # type: ignore[union-attr]


def test_a_late_reviewer_is_refused_a_kit_change_before_anything_is_published(
    strict_worlds: tuple[_World, _World], tmp_path: Path
) -> None:
    """A kit change was planned against the instance as it was (ownership,
    requirements, provider pins, local edits); its old bytes at a later head are not
    the act a fresh `kit add` is, so a late reviewer's challenge does not land it. It
    refuses before anything is evaluated or published, naming the author's command."""

    from cruxible_client.contracts.principals import PRINCIPAL_ID_HEADER
    from tests.test_server.test_late_signer_landing import register_late

    publisher, consumer = strict_worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}), _claim_type(PLAN, {"type": "string"}))
    release = publisher.build("1.0.0")
    proposed = playbill_api.playbill_kit_add(
        consumer.instance_id, KitAddRequest(bundle=release, source="test", dry_run=False)
    )
    assert proposed.status == "proposed" and proposed.approval_required, proposed
    assert proposed.proposal_id is not None
    register_late(
        consumer.http,
        consumer.instance_id,
        tmp_path,
        consumer.reviewer_key,
        tmp_path / "consumer-operator-custody" / "operator.ed25519",
    )
    evidence = get_playbill_manager().get(consumer.instance_id).proposal_evidence()
    admissions = evidence.list_admissions()
    before = consumer.tree()

    refused = consumer.http.post(
        f"/api/v1/{consumer.instance_id}/proposals/{proposed.proposal_id}/approval-challenge",
        json={"signer_id": "late"},
        headers={PRINCIPAL_ID_HEADER: "late"},
    )

    assert refused.status_code == 400, refused.text
    body = refused.json()
    assert body["error_code"] == "cruxible.proposal.readmit_requires_resubmission"
    assert "kit change planned against an earlier state" in body["message"]
    assert "adds kit acme again at the current head (kit add)" in body["message"]
    assert body["repair"]["operation"] == "cruxible.kit.add"
    assert "migration" not in body["message"]
    assert evidence.list_admissions() == admissions
    assert evidence.read_withdrawal(proposed.proposal_id) is None
    assert consumer.tree() == before
    # As on rc, a kit change holding ClaimTypes is never rebased by its bytes, so an
    # approval by a reviewer present at its base refuses too, saying it is a kit change.
    base = f"/api/v1/{consumer.instance_id}/proposals/{proposed.proposal_id}"
    challenge = consumer.http.post(f"{base}/approval-challenge", json={"signer_id": "reviewer"})
    assert challenge.status_code == 200, challenge.text
    attestation = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=consumer.reviewer_key,
        expected_public_key=challenge.json()["signer_principal"]["public_key"],
        forbidden_roots=(),
    ).sign(ApprovalStatement.model_validate(challenge.json()["statement"]))
    approved = consumer.http.post(
        f"{base}/approvals", json={"attestation": attestation.model_dump(mode="json")}
    )
    assert approved.status_code == 400, approved.text
    assert approved.json()["error_code"] == "cruxible.proposal.readmit_requires_resubmission"
    assert "kit change planned against an earlier state" in approved.json()["message"]
    assert evidence.list_admissions() == admissions
    assert evidence.read_withdrawal(proposed.proposal_id) is None
    assert consumer.tree() == before


def _late_kit_refusals(
    consumer: _World, proposal_id: str, late_key: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, str]:
    """The late signer's refused approval as CLI `proposal approve` and MCP
    `cruxible_proposal_approve` print it, both over the wire to this daemon."""

    import asyncio

    from click.testing import CliRunner
    from mcp.shared.memory import create_connected_server_and_client_session

    from cruxible_core.cli.main import cli
    from cruxible_core.mcp import handlers
    from cruxible_core.mcp.server import create_server

    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = consumer.http  # type: ignore[assignment]
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: transport)
    cli_result = CliRunner().invoke(
        cli,
        [
            "--server-url",
            "https://playbill.invalid",
            "--instance-id",
            consumer.instance_id,
            "proposal",
            "approve",
            proposal_id,
            "--signer-id",
            "late",
            "--key",
            str(late_key),
            "--yes",
        ],
    )
    assert cli_result.exit_code == 1, cli_result.output

    monkeypatch.delenv("CRUXIBLE_MCP_PROFILE", raising=False)
    monkeypatch.setenv("CRUXIBLE_MCP_KEY_DIR", str(late_key.parent))
    monkeypatch.setenv("CRUXIBLE_INSTANCE_ID", consumer.instance_id)
    monkeypatch.setattr(handlers, "_get_client", lambda: transport)
    server = create_server()

    async def exercise() -> str:
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            await session.initialize()
            result = await session.call_tool(
                "cruxible_proposal_approve", {"proposal_id": proposal_id, "signer_id": "late"}
            )
            assert result.isError
            return " ".join(block.text for block in result.content if hasattr(block, "text"))

    return cli_result.output, asyncio.run(exercise())


@pytest.mark.parametrize("change", ["add", "remove"])
def test_a_late_signer_on_a_kit_change_is_told_the_kits_own_command(
    strict_worlds: tuple[_World, _World],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    """A removal and an addition share the `kit-{id}-{digest}` target; the refusal's
    repair followed the target alone and told a late signer on a removal to run
    `kit add`, which would add the kit back. A removal is told `kit remove acme`, an
    addition `kit add`, in the prose and the repair alike, on CLI and MCP."""

    from cruxible_client.contracts.principals import PRINCIPAL_ID_HEADER
    from tests.test_server.test_late_signer_landing import register_late

    publisher, consumer = strict_worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}), _claim_type(PLAN, {"type": "string"}))
    release = publisher.build("1.0.0")
    if change == "remove":
        assert consumer.add(release).status == "proposed"  # approved and activated
        proposed = playbill_api.playbill_kit_remove(
            consumer.instance_id, KitRemoveRequest(kit_id="acme", dry_run=False)
        )
    else:
        proposed = playbill_api.playbill_kit_add(
            consumer.instance_id, KitAddRequest(bundle=release, source="test", dry_run=False)
        )
    assert proposed.status == "proposed" and proposed.proposal_id is not None, proposed
    # The kit door records the transition as a typed field on the admission.
    from cruxible_core.service.proposals.proposals import _proposal_result

    admitted = _proposal_result(
        get_playbill_manager().get(consumer.instance_id), proposed.proposal_id
    ).admission
    assert admitted.kit_transition == change
    late_key = register_late(
        consumer.http,
        consumer.instance_id,
        tmp_path,
        consumer.reviewer_key,
        tmp_path / "consumer-operator-custody" / "operator.ed25519",
    )

    wire = consumer.http.post(
        f"/api/v1/{consumer.instance_id}/proposals/{proposed.proposal_id}/approval-challenge",
        json={"signer_id": "late"},
        headers={PRINCIPAL_ID_HEADER: "late"},
    ).json()
    cli_text, mcp_text = _late_kit_refusals(consumer, proposed.proposal_id, late_key, monkeypatch)

    assert wire["error_code"] == "cruxible.proposal.readmit_requires_resubmission"
    if change == "remove":
        assert wire["repair"] == {
            "operation": "cruxible.kit.remove",
            "arguments": {"kit_id": "acme"},
        }, wire
        assert "removes kit acme again at the current head (kit remove)" in wire["message"]
        assert "cruxible kit remove acme" in cli_text
        assert "cruxible kit remove acme" in mcp_text and "on the CLI" in mcp_text
        assert "cruxible_kit_remove" not in mcp_text
        for text in (wire["message"], cli_text, mcp_text):
            assert "kit add" not in text and "cruxible_kit_add" not in text
    else:
        assert wire["repair"]["operation"] == "cruxible.kit.add", wire
        assert "adds kit acme again at the current head (kit add)" in wire["message"]
        # Review F-002: this kit came from a local folder (source "test"). The daemon
        # holds its bytes, not its path, and no registry reference is invented from
        # its id: the message names the release and the recorded folder, and the
        # path stays the author's operand.
        assert wire["repair"]["arguments"] == {}, wire
        assert (
            "kit acme 1.0.0, from the kit directory, layout or registry reference it was "
            "added from (recorded as test)" in wire["message"]
        )
        assert "acme:1.0.0" not in wire["message"] + cli_text + mcp_text
        assert "cruxible kit add '<KIT>'" in cli_text
        for text in (wire["message"], cli_text, mcp_text):
            assert "kit remove" not in text and "cruxible_kit_remove" not in text


def test_a_stale_kit_repair_names_only_the_bundled_base_kit_the_daemon_recognizes() -> None:
    """coldps-01, review F-002 and F-015: `kit add base` is printed only for the base kit
    this core bundles, recognized by id and content digest. A recorded source is a
    free-form label and is never a command: not a folder named `bundled`, not a
    slash-bearing `--source` value, not a registry reference the daemon never resolved."""

    from cruxible_client.contracts.kit_requires import KitRequirement
    from cruxible_client.contracts.kits import KitReceipt
    from cruxible_core.kits.base_kit import bundled_base_kit
    from cruxible_core.service.kits import _required_kit_reference, bundled_base_reference
    from cruxible_core.service.proposals.proposals import _kit_reference

    bundled = bundled_base_kit().manifest
    other = "sha256:" + "a" * 64

    def receipt(kit_id: str, digest: str, source: str | None) -> KitReceipt:
        return KitReceipt.model_construct(
            kit_id=kit_id, version="1.2.3", content_digest=digest, source=source
        )

    for label in ("bundled", "anything", None):
        assert _kit_reference(receipt("base", bundled.content_digest, label), "base") == "base"
    # A non-base kit from a directory named `bundled`, and a kit that is only named base.
    assert _kit_reference(receipt("acme", other, "bundled"), "acme") is None
    assert _kit_reference(receipt("base", other, "bundled"), "base") is None
    for label in ("acme-build", "team/acme", "registry.example/kits/acme@sha256:" + "b" * 64):
        assert _kit_reference(receipt("acme", other, label), "acme") is None
    assert _kit_reference(None, "base") is None
    # The same rule where a kit add repairs itself (staged bytes missing).
    assert bundled_base_reference("base", bundled.content_digest) == "base"
    assert bundled_base_reference("acme", bundled.content_digest) is None
    # A required kit: `base` only when the bundled kit meets the requirement.
    met = KitRequirement(kit_id="base", min_version=bundled.version)
    assert _required_kit_reference(met) == "base"
    assert _required_kit_reference(KitRequirement(kit_id="base", min_version="999.0.0")) is None
    assert _required_kit_reference(KitRequirement(kit_id="web", min_version="1.0.0")) is None


def _retire(world: _World, predicate: str) -> tuple[str, ...]:
    """Retire one ClaimType by an authored succession; returns the submit's warnings."""

    current = world.claim_type(predicate)
    retired = current.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired", predecessor_digest=claim_type_digest(current).tagged
            )
        }
    )
    with world.pb.tx(because="We no longer track plans.", accept="never") as tx:
        tx.add_definitions(
            ClaimTypeSuccessionInput(kind="claim_type_succession", successor=retired)
        )
    assert tx.receipt is not None and tx.receipt.outcome is not None
    assert tx.receipt.proposal_id is not None, tx.receipt
    world.approve(tx.receipt.proposal_id)
    world.pb.refresh()
    return tx.receipt.outcome.kit_warnings


def test_s7_an_upgrade_keeps_a_definition_the_consumer_retired(
    worlds: tuple[_World, _World],
) -> None:
    """S7: your retirement stands across an upgrade, unasked; a dependent on it refuses."""

    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}), _claim_type(PLAN, {"type": "string"}))
    consumer.add(publisher.build("1.0.0"))
    # Retiring what a kit bundles says so, naming the kit (until revive lands).
    assert _retire(consumer, PLAN) == (
        f"ClaimType:{PLAN} is bundled by kit acme; once retired it stays retired across "
        "acme's upgrades",
    )
    publisher.succeed(SEATS, {"type": "integer", "minimum": 0})

    upgraded = consumer.add(publisher.build("1.1.0"))

    assert upgraded.status == "accepted", upgraded.detail
    assert {(item.path, item.action, item.consequence) for item in upgraded.plan} == {
        (_path(PLAN), "keep", "consumer_retired"),
        (_path(SEATS), "replace", None),
    }
    assert consumer.claim_type(PLAN).lifecycle.state == "retired"
    # It stays the kit's: the next upgrade keeps it retired again, still unasked.
    (installed,) = _installed(playbill_api.playbill_kit_status(consumer.instance_id))
    assert installed.version == "1.1.0" and installed.kept == ()
    assert any(
        item.path == _path(PLAN) and item.consequence == "consumer_retired"
        for item in consumer.add(publisher.build("1.1.0")).plan
    )

    # A release that adds a definition depending on it refuses, naming both.
    _author_query(publisher, _query("acme.plans", (PLAN,)))
    with pytest.raises(RequestRefusedError) as refused:
        consumer.add(publisher.build("1.2.0"))
    assert refused.value.error_code == "cruxible.kit.retired_dependency"
    assert "acme.plans" in str(refused.value) and f"ClaimType:{PLAN}" in str(refused.value)


@pytest.mark.parametrize(
    ("recorded", "rationale", "removal"),
    [
        ("remove", "Install kit acme 1.0.0.", True),  # the typed field wins over prose
        ("add", "Remove kit acme 1.0.0.", False),
        (None, "Remove kit acme 1.0.0.", True),  # recorded before the field: the prose
        (None, "Upgrade kit acme from 1.0.0 to 1.1.0.", False),
    ],
)
def test_a_kit_removal_is_read_from_its_recorded_transition_then_its_rationale(
    recorded: str | None, rationale: str, removal: bool
) -> None:
    from types import SimpleNamespace

    from cruxible_core.service.proposals.proposals import _is_kit_removal, author_repair

    source = SimpleNamespace(
        admission=SimpleNamespace(
            actor_id="owner",
            target_ref="refs/proposals/owner/kit-acme-0123456789abcdef",
            rationale=rationale,
            kit_transition=recorded,
        )
    )

    assert _is_kit_removal(source) is removal  # type: ignore[arg-type]
    assert author_repair(source).operation == (  # type: ignore[arg-type]
        "cruxible.kit.remove" if removal else "cruxible.kit.add"
    )


def test_kit_status_drops_a_kit_add_once_its_proposal_lands(
    strict_worlds: tuple[_World, _World],
) -> None:
    """B2/coldcli-02: kit status kept saying "kit add proposed" after the proposal landed."""

    _publisher, consumer = strict_worlds
    # Under independent approval creation's base kit add stopped at its proposal.
    (base,) = playbill_api.playbill_kit_status(consumer.instance_id).resumes
    assert base.kit_id == "base" and base.state == "proposed" and base.proposal_open
    assert base.proposal_id is not None

    consumer.approve(base.proposal_id)

    status = playbill_api.playbill_kit_status(consumer.instance_id)
    assert status.resumes == ()
    assert [kit.kit_id for kit in status.kits] == ["base"]


def test_re_adding_retired_definitions_refuses_once_counted_with_its_repair(
    worlds: tuple[_World, _World],
) -> None:
    """sec N1: the re-add repeated one revival refusal per definition, said "you
    retired" and printed a Proposal line. The law still refuses (a retired definition
    is not revived in 0.5.0); the answer says it once per kind, counted, with the
    repair, and lands nothing."""

    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}), _claim_type(PLAN, {"type": "string"}))
    release = publisher.build("1.0.0")
    consumer.add(release)
    consumer.settle(
        playbill_api.playbill_kit_remove(
            consumer.instance_id, KitRemoveRequest(kit_id="acme", dry_run=False)
        )
    )
    before = consumer.tree()
    expected = (
        "Refused: cruxible.claim_type.lifecycle_invalid: A retired ClaimType cannot be revived "
        "or revised. (2 definitions). Definitions retired here cannot be added back in this "
        "release: add the kit on a new instance"
    )

    preview = _kit_preview(consumer, KitAddRequest(bundle=release, source="test"))
    assert preview.status == "would_block" and preview.detail == expected
    assert {item.consequence for item in preview.plan} == {"re_adds_retired"}
    committed = playbill_api.playbill_kit_add(
        consumer.instance_id, KitAddRequest(bundle=release, source="test", dry_run=False)
    )

    assert committed.status == "blocked" and committed.detail == expected
    assert not committed.proposal_open
    assert consumer.tree() == before


def test_a_repeated_kit_refusal_prints_once_with_its_count() -> None:
    """sec N1: one revival refusal per retired definition ran together on one line."""

    from cruxible_client.contracts.diagnostics import CompilerDiagnostic
    from cruxible_core.service.kits import _kit_refusal_detail

    def refusal(kind: str) -> CompilerDiagnostic:
        return CompilerDiagnostic(
            code=f"cruxible.{kind}.revival_refused",
            severity="error",
            message=f"A retired {kind} cannot be revived.",
        )

    detail = _kit_refusal_detail(
        [refusal("subject_kind")] * 10 + [refusal("trigger")], {}, removal=False
    )

    assert detail == (
        "Refused: cruxible.subject_kind.revival_refused: A retired subject_kind cannot be "
        "revived. (10 definitions); cruxible.trigger.revival_refused: A retired trigger "
        "cannot be revived."
    )


def test_kit_status_keeps_a_kit_add_whose_proposal_awaits_readmit(
    strict_worlds: tuple[_World, _World], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review F-009: an overlapping head change leaves the add's proposal awaiting
    readmit; status kept only exactly-open proposals and dropped it."""

    from cruxible_core.service.proposals import proposals

    _publisher, consumer = strict_worlds
    monkeypatch.setattr(
        proposals, "proposal_inventory_status", lambda _instance, _id: "awaiting_readmit"
    )

    (base,) = playbill_api.playbill_kit_status(consumer.instance_id).resumes

    assert base.kit_id == "base" and base.state == "proposed"
    assert base.proposal_awaiting_readmit and not base.proposal_open


def test_kit_status_carries_the_base_kit_digest_only_where_its_repair_is_printed(
    strict_worlds: tuple[_World, _World], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-two F-009: a client tells the bundled base kit by id and content digest;
    the recorded body is read only for the base kit's row awaiting readmit."""

    from cruxible_core.kits.base_kit_pin import BASE_KIT_PIN
    from cruxible_core.service.proposals import proposals

    _publisher, consumer = strict_worlds
    (open_row,) = playbill_api.playbill_kit_status(consumer.instance_id).resumes
    assert open_row.proposal_open and open_row.content_digest is None
    monkeypatch.setattr(
        proposals, "proposal_inventory_status", lambda _instance, _id: "awaiting_readmit"
    )
    (base,) = playbill_api.playbill_kit_status(consumer.instance_id).resumes
    assert (base.kit_id, base.content_digest) == (BASE_KIT_PIN.kit_id, BASE_KIT_PIN.content_digest)


def test_a_removal_that_retires_nothing_promises_no_re_add(
    worlds: tuple[_World, _World],
) -> None:
    """Round-four finding 1: a member retired earlier by ordinary authoring is skipped
    by removal yet still blocks a re-add, so the preview says only `retires nothing`."""

    publisher, consumer = worlds
    publisher.author(_claim_type(SEATS, {"type": "integer"}))
    consumer.add(publisher.build("1.0.0"))
    seats = consumer.claim_type(SEATS)
    consumer.author(
        successions=(
            seats.model_copy(
                update={
                    "lifecycle": ArtifactLifecycle(
                        predecessor_digest=claim_type_digest(seats).tagged, state="retired"
                    )
                }
            ),
        )
    )

    preview = playbill_api.playbill_kit_remove(
        consumer.instance_id, KitRemoveRequest(kit_id="acme")
    )

    assert preview.status == "would_propose"
    assert not any(item.action == "retire" for item in preview.plan)
    assert preview.detail == "retires nothing"


def test_the_new_instance_repair_follows_a_refused_revival_not_a_kept_path() -> None:
    """Round-four finding 2: a kept retired path carries re_adds_retired without being
    written, so an unrelated refusal (a dependent Claim's incomplete closure on the
    replaced path) must not tell the operator to use a new instance."""

    from cruxible_client.contracts.diagnostics import CompilerDiagnostic
    from cruxible_client.contracts.kits import KitPathPlan
    from cruxible_client.contracts.semantic import SemanticAddress
    from cruxible_core.service.kits import _refused_revival

    seats, plan_path = _path(SEATS), _path(PLAN)

    def refusal(code: str, path: str) -> CompilerDiagnostic:
        return CompilerDiagnostic(
            code=code,
            severity="error",
            message="refused",
            subject=SemanticAddress.whole_artifact(path),
        )

    mixed = (
        KitPathPlan(
            path=seats,
            action="keep",
            identity=f"ClaimType:{SEATS}",
            consequence="re_adds_retired",
        ),
        KitPathPlan(path=plan_path, action="replace", identity=f"ClaimType:{PLAN}"),
    )
    closure = refusal("cruxible.change_set.incomplete_closure", plan_path)
    assert not _refused_revival([closure], mixed)
    assert not _refused_revival([refusal("cruxible.claim_type.lifecycle_invalid", seats)], mixed)

    revived = (
        KitPathPlan(
            path=seats,
            action="replace",
            identity=f"ClaimType:{SEATS}",
            consequence="re_adds_retired",
        ),
    )
    assert _refused_revival([refusal("cruxible.claim_type.lifecycle_invalid", seats)], revived)
    assert not _refused_revival([closure], revived)
