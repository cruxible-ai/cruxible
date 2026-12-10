"""Install, move and head maintenance stay flat with retained build populations."""

import sqlite3
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from cruxible_client.contracts.providers import (
    ProviderDistributionRef,
    ProviderImplementationManifest,
    ProviderLocalDistributionPin,
    ProviderLocalEnvBackendPin,
    ProviderRuntimeManifest,
    provider_path,
    render_provider,
)
from cruxible_core.compiler.compiler import CURRENT_COMPILER
from cruxible_core.derived.derived_state import SnapshotTree
from cruxible_core.indexes.provider_heads import refresh_provider_heads
from cruxible_core.indexes.typed_sqlite import insert_members, parse_static_owners, replace_rows
from cruxible_core.indexes.typed_state import insert_owners, schema_sql
from cruxible_core.providers.builds import indexed_newest_provider
from cruxible_core.providers.package_registration import PackageRegistrationDocumentV1
from cruxible_core.service.procedures.provider_installation import _definition_changes
from tests.core_support._projection_support import MemoryLedger, accepted_coordinate
from tests.support.declared_operations import registration_document
from tests.support.operation_world import VALUE, contract_files
from tests.support.operation_world import operation as _operation

#: The fixture provider's single build-independent entrypoint.
NAME = "scale-demo-provider"
_ENTRYPOINT = "demo.runtime:Provider"


def _registration_document() -> PackageRegistrationDocumentV1:
    """A schema-3 package registering one pure ``compute`` operation.

    Replaces the historical schema-1 wheel-registration fixture this file
    used (``test_package_metadata_inert.build_inert_wheel()``, schema 1, a
    ProviderInterface-era shape ``read_package_registration()`` now hard-
    refuses). Operations live inline on a provider build now (B2 noun
    removal), with no separate registration artifact to accept beside it.
    """

    served = (_operation(entrypoint=_ENTRYPOINT),)
    manifest = ProviderRuntimeManifest(
        provider_id=NAME,
        distribution=ProviderDistributionRef(name=NAME, version="1.0.0"),
        supported_protocol_majors=(2,),
        implementations=(
            ProviderImplementationManifest(
                entrypoint=_ENTRYPOINT,
                backends=("local_env",),
                deterministic=True,
            ),
        ),
    )
    return registration_document(manifest, served, (VALUE,))


def test_install_work_is_flat_with_unrelated_build_population(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = _registration_document()
    provider = document.provider_definition(
        distribution=ProviderLocalDistributionPin(
            name=NAME,
            version="1.0.0",
            filename=f"{NAME}-1.0.0-py3-none-any.whl",
            sha256="sha256:" + "a" * 64,
        ),
        local_env=ProviderLocalEnvBackendPin(
            lock_sha256="sha256:" + "b" * 64,
            materialization_digests={"linux-cp313": "sha256:" + "c" * 64},
        ),
        control_domain="operator",
        operations=document.pinned_operations(),
    )
    work = []
    for size in (20, 200):
        # Invalid bytes deliberately fail if installation parses another name's build.
        tree = SnapshotTree(
            {
                **contract_files(),
                **{f"providers/other/{i:064x}.json": b"unrelated" for i in range(size)},
            }
        )
        instance = _instance(tmp_path / str(size), tree)
        count = 0
        original = SnapshotTree.__getitem__

        def counted(self, path):
            nonlocal count
            count += 1
            return original(self, path)

        with monkeypatch.context() as scoped:
            scoped.setattr(SnapshotTree, "__getitem__", counted)
            _candidate, paths, installed = _definition_changes(
                instance, document, provider, "a" * 40
            )
        assert installed.identity == provider.identity
        # The build's own path only: no separate ProviderInterface registration
        # path exists anymore (B2 noun removal; operations live inline).
        assert len(paths) == 1
        work.append(count)
    print("work at 20/200 builds:", work)
    assert work[0] == work[1], work


def _instance(tmp_path, tree):
    coordinate = accepted_coordinate(MemoryLedger(tmp_path / "repository", tree)).model_copy(
        update={"compiler": CURRENT_COMPILER}
    )
    connection = sqlite3.connect(":memory:")
    connection.executescript(schema_sql())
    return SimpleNamespace(
        immutable_tree_at=lambda _oid: tree,
        coordinate_for_oid=lambda _oid: coordinate,
        accepted_coordinate=lambda: coordinate,
        bind_accepted_projection=lambda _coordinate: nullcontext(
            SimpleNamespace(typed=SimpleNamespace(connection=connection))
        ),
        connection=connection,
        coordinate=coordinate,
        tree=tree,
    )


@pytest.fixture
def package(tmp_path):
    document = _registration_document()

    def build(number):
        return document.provider_definition(
            distribution=ProviderLocalDistributionPin(
                name=NAME,
                version="1.0.0",
                filename=f"{NAME}-1.0.0-py3-none-any.whl",
                sha256=f"sha256:{number:064x}",
            ),
            local_env=ProviderLocalEnvBackendPin(
                lock_sha256="sha256:" + "b" * 64,
                materialization_digests={"linux-cp313": "sha256:" + "c" * 64},
            ),
            control_domain="operator",
            operations=document.pinned_operations(),
        )

    return document, build


def _population(tmp_path, package, size):
    document, build = package
    providers = tuple(build(i + 1) for i in range(size))
    tree = SnapshotTree(
        {
            **contract_files(),
            **{provider_path(p.identity.name): render_provider(p) for p in providers},
        }
    )
    instance = _instance(tmp_path / str(size), tree)
    connection = instance.connection
    insert_members(connection, tree, instance.coordinate.git_object_format)
    insert_owners(
        connection,
        parsed=parse_static_owners(tree, accepted=instance.coordinate),
        blobs=tree,
    )
    connection.executemany(
        "INSERT INTO provider_registration_order VALUES (?,'',?)",
        ((provider_path(p.identity.name), i + 1) for i, p in enumerate(providers)),
    )
    refresh_provider_heads(connection, tree)
    return instance, providers


def _work(instance, monkeypatch, operation):
    reads = 0
    instructions = 0
    original = SnapshotTree.__getitem__

    def counted(self, path):
        nonlocal reads
        reads += 1
        return original(self, path)

    def step():
        nonlocal instructions
        instructions += 1
        return 0

    instance.connection.set_progress_handler(step, 1)
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(SnapshotTree, "__getitem__", counted)
            operation()
    finally:
        instance.connection.set_progress_handler(None, 0)
    return reads, instructions


def test_install_work_is_flat_with_same_name_build_population(tmp_path, monkeypatch, package):
    document, build = package
    work = []
    for size in (20, 200):
        instance, providers = _population(tmp_path, package, size)

        def install():
            _candidate, paths, installed = _definition_changes(
                instance, document, build(1000), "a" * 40
            )
            assert len(paths) == 1
            assert installed.identity == build(1000).identity
            assert (
                indexed_newest_provider(instance.connection, NAME).identity
                == providers[-1].identity.qualified
            )

        work.append(_work(instance, monkeypatch, install))
        instance.connection.close()
    print("work at 20/200 builds:", work)
    assert work[0] == work[1], work


@pytest.mark.parametrize("pinners", [0, 1])
def test_move_work_is_flat_with_same_name_build_population(tmp_path, monkeypatch, package, pinners):
    from cruxible_client.contracts.provider_installation import ProviderMoveRequest
    from cruxible_core.providers.build_moves import SettledMoves
    from cruxible_core.service.procedures import provider_builds as service

    work = []
    for size in (20, 200):
        instance, providers = _population(tmp_path, package, size)
        old, newest = providers[0], providers[-1]
        if pinners:
            # Selection needs only the source directory row: indexed_move_pinners
            # joins provider_pinners against `lines` (a Line binds a build, B2 --
            # a Procedure no longer does). Full Line rewriting and admission run
            # in the server multibuild tests.
            instance.connection.execute(
                "INSERT INTO lines VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "Line:one",
                    "lines/one.json",
                    "fixture",
                    "sha256:" + "1" * 64,
                    None,
                    1,
                    "live",
                    "sha256:" + "4" * 64,
                    1,
                    "Procedure:one",
                    "sha256:" + "2" * 64,
                    1,
                ),
            )
            from cruxible_client.contracts.providers import provider_digest

            instance.connection.execute(
                "INSERT INTO provider_pinners VALUES (?,?,?,?)",
                ("Line:one", old.identity.qualified, provider_digest(old).tagged, NAME),
            )
        seen = []

        def settle(
            tree,
            *,
            writes,
            connection,
            movers=(),
            moves=None,
            keep=frozenset(),
            retire_with=frozenset(),
            by_name=False,
            retain_observation_settle=False,
            settle_demotion="kit_change",
        ):
            assert by_name
            seen.extend(movers)
            return SettledMoves()

        with monkeypatch.context() as scoped:
            scoped.setattr(service, "settle_changes", settle)
            scoped.setattr(
                service,
                "change_scope",
                lambda *a, **kw: nullcontext(
                    SimpleNamespace(head=instance.coordinate, previewing=True)
                ),
            )

            def move():
                result = service.service_move_provider(
                    instance,
                    ProviderMoveRequest(provider=NAME),
                    actor_id="operator",
                    timestamp="2026-10-15T00:00:00.000000Z",
                )
                assert result.to.resolved == newest.identity.name
                assert result.status == "unchanged"

            work.append(_work(instance, scoped, move))
        assert len(seen) == pinners
        if seen:
            assert seen[0].from_build == old.identity.name
            assert seen[0].to_build == newest.identity.name
        instance.connection.close()
    print("work at 20/200 builds:", work)
    assert work[0] == work[1], work


def test_head_updates_are_flat_and_retirement_falls_back(tmp_path, monkeypatch, package):
    from cruxible_client.contracts.artifacts import ArtifactLifecycle
    from cruxible_client.contracts.providers import provider_digest

    work = []
    for size in (20, 200):
        instance, providers = _population(tmp_path, package, size)
        original = providers[-1]
        retired = original.model_copy(
            update={
                "lifecycle": ArtifactLifecycle(
                    state="retired",
                    predecessor_digest=provider_digest(original).tagged,
                )
            }
        )
        path = provider_path(original.identity.name)
        changed = {path: render_provider(retired)}

        def retire():
            replace_rows(
                instance.connection,
                request=instance.coordinate,
                parsed=parse_static_owners(changed, accepted=instance.coordinate),
                sources=changed,
                changed_paths=(path,),
                whole_checks=False,
            )
            assert (
                indexed_newest_provider(instance.connection, NAME).identity
                == providers[-2].identity.qualified
            )
            assert (
                instance.connection.execute(
                    "SELECT build_count FROM provider_control_domains WHERE provider_name=?",
                    (NAME,),
                ).fetchone()[0]
                == size
            )

        work.append(_work(instance, monkeypatch, retire))
        instance.connection.close()
    print("work at 20/200 builds:", work)
    assert work[0] == work[1], work


def test_accepted_head_preserves_registration_order_and_reconstructs(tmp_path, package):
    """A later build's metadata-only re-accept never re-registers an older head.

    The historical "interfaces=True" first-accept step (a separately
    registered ProviderInterface artifact beside the build) has no surviving
    equivalent -- operations live inline on a provider build now, with no
    parallel acceptance step -- so it is dropped; registration order and head
    reconstruction over plain provider builds are otherwise unchanged.
    """

    from cruxible_client.contracts.artifacts import ArtifactLifecycle
    from cruxible_client.contracts.providers import provider_digest
    from cruxible_core.errors import RequestRefusedError
    from cruxible_core.indexes.typed_sqlite import authenticate_source_rows
    from tests.core_support._p2b1_support import provider_v2
    from tests.core_support._support import initialize_local
    from tests.test_indexes.test_resolution_contracts import _accept_tree

    (tmp_path / "accepted").mkdir()
    instance, owner = initialize_local(tmp_path / "accepted")
    from cruxible_client.contracts.named_references import name_provider

    document, frozen_build = package

    def build(i):
        return name_provider(frozen_build(i))

    first, second, third, fourth = (build(i) for i in range(1, 5))

    def accept(label, providers):
        tree = instance.tree_at(instance.accepted_coordinate().git_oid)
        tree.update(
            {
                **contract_files(),
                **{provider_path(p.identity.name): render_provider(p) for p in providers},
            }
        )
        _accept_tree(
            instance, owner, tree, timestamp="2026-10-15T00:00:00.000000Z", proposal_name=label
        )

    def head():
        with instance.bind_accepted_projection(instance.accepted_coordinate()) as projection:
            authenticate_source_rows(projection, repository=instance._ledger)
            return indexed_newest_provider(projection.typed.connection, NAME)

    accept("first", (first,))
    first_coordinate = instance.accepted_coordinate()
    assert head().identity == first.identity.qualified
    accept("second", (second,))
    assert head().identity == second.identity.qualified
    # Metadata accepted later must not re-register the older build.
    first = first.model_copy(
        update={
            "signing_keys": provider_v2().signing_keys,
            "lifecycle": ArtifactLifecycle(predecessor_digest=provider_digest(first).tagged),
        }
    )
    accept("metadata", (first,))
    assert head().identity == second.identity.qualified
    second = second.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired",
                predecessor_digest=provider_digest(second).tagged,
            )
        }
    )
    accept("retire", (second,))
    assert head().identity == first.identity.qualified
    _candidate, _paths, carried = _definition_changes(
        instance, document, build(1000), instance.accepted_coordinate().git_oid
    )
    assert carried.signing_keys == first.signing_keys
    # Historical projections keep their own name head.
    with instance.bind_accepted_projection(first_coordinate) as projection:
        assert (
            indexed_newest_provider(projection.typed.connection, NAME).identity
            == first.identity.qualified
        )
    accept("together", (third, fourth))
    with pytest.raises(RequestRefusedError, match="several live builds"):
        head()
    third = third.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired",
                predecessor_digest=provider_digest(third).tagged,
            )
        }
    )
    accept("break-tie", (third,))
    assert head().identity == fourth.identity.qualified


def test_admission_domain_work_is_flat_with_same_name_build_population(
    tmp_path, monkeypatch, package
):
    from cruxible_core.indexes.evaluated_state import EvaluationRows
    from cruxible_core.proposals.proposals import _sibling_control_domains

    work = []
    for size in (20, 200):
        instance, _providers = _population(tmp_path, package, size)
        _document, build = package
        desired = build(1000)
        path = provider_path(desired.identity.name)
        rows = EvaluationRows(
            SimpleNamespace(
                _connection=instance.connection,
                typed=SimpleNamespace(),
                accepted=instance.coordinate,
            )
        )
        rows.changed = {path: render_provider(desired)}

        def domains():
            assert _sibling_control_domains(instance.tree, desired, path, rows.states) == frozenset(
                {"operator"}
            )

        work.append(_work(instance, monkeypatch, domains))
        # Other new builds in this same candidate must participate in the law.
        hostile = build(1001).model_copy(update={"control_domain": "other"})
        rows.changed = {
            path: render_provider(desired),
            provider_path(hostile.identity.name): render_provider(hostile),
        }
        rows._resolved.clear()
        assert _sibling_control_domains(instance.tree, desired, path, rows.states) == frozenset(
            {"operator", "other"}
        )
        instance.connection.close()
    print("work at 20/200 builds:", work)
    assert work[0] == work[1], work


@pytest.mark.parametrize("pinners", [0, 1])
@pytest.mark.parametrize("preview", [True, False])
def test_kit_mover_discovery_is_flat_with_retained_builds(
    tmp_path, monkeypatch, package, pinners, preview
):
    from cruxible_client.contracts.providers import provider_digest
    from cruxible_core.service.kits import _kit_movers, _kit_moves

    work = []
    for size in (20, 200):
        instance, providers = _population(tmp_path, package, size)
        old, target = providers[0], providers[-1]
        if pinners:
            # indexed_move_pinners joins provider_pinners against `lines` (a
            # Line binds a build, B2 -- a Procedure no longer does).
            instance.connection.execute(
                "INSERT INTO lines VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "Line:one",
                    "lines/one.json",
                    "fixture",
                    "sha256:" + "1" * 64,
                    None,
                    1,
                    "live",
                    "sha256:" + "4" * 64,
                    1,
                    "Procedure:one",
                    "sha256:" + "2" * 64,
                    1,
                ),
            )
            instance.connection.execute(
                "INSERT INTO provider_pinners VALUES (?,?,?,?)",
                ("Line:one", old.identity.qualified, provider_digest(old).tagged, NAME),
            )
        shipped = SimpleNamespace(provider_id=NAME, build=target.identity.name)

        def select():
            movers = _kit_movers(instance.connection, instance.tree, (shipped,), {})
            assert len(movers) == pinners
            assert all(
                mover.from_build == old.identity.name and mover.to_build == target.identity.name
                for mover in movers
            )
            # Preview and commit share discovery; commit also builds mappings.
            if not preview:
                assert len(_kit_moves(instance.tree, movers)) == pinners

        work.append(_work(instance, monkeypatch, select))
        instance.connection.close()
    assert work[0] == work[1], work


# "authoring"/"interface"/"discovery" routes are dropped: they exercised
# `cruxible_core.authoring.procedure_source.accepted_build_resolver` and
# `cruxible_core.service.discovery.discovery.accepted_provider_interfaces`,
# both removed with ProviderInterface (B2 noun removal); no replacement
# resolver with this "resolved + considered candidates" shape exists. The
# "blueprint" route went with the unused `get._fitting_names` helper. The
# catalog route exercises a mechanism that is still live.
def test_read_work_is_flat_with_metadata_history(tmp_path, monkeypatch, package):
    from cruxible_core.indexes.history.history_index import _MEMBER_SCHEMA
    from cruxible_core.service.procedures.provider_installation import installed_providers

    work = []
    for size in (20, 200):
        instance, providers = _population(tmp_path / str(size), package, 2)
        instance.connection.executescript(_MEMBER_SCHEMA)
        for seq in range(1, size + 1):
            row = providers[0]
            instance.connection.execute(
                "INSERT INTO accepted_member_locations VALUES (?,?,?,?,?,?,?)",
                (
                    seq,
                    0,
                    provider_path(row.identity.name),
                    "provider",
                    row.identity.qualified,
                    "sha256:" + f"{seq:064x}",
                    1,
                ),
            )
        typed = SimpleNamespace(
            connection=instance.connection,
            member_bytes=lambda path: instance.tree[path],
            prefetch_members=lambda paths: None,
        )
        instance.bind_accepted_projection = lambda _: nullcontext(SimpleNamespace(typed=typed))

        def read():
            assert len(installed_providers(instance)) == 2

        work.append(_work(instance, monkeypatch, read))
        instance.connection.close()
    assert work[0] == work[1], work


def test_exact_authoring_read_does_not_enumerate_sibling_builds(tmp_path, monkeypatch, package):
    """F02: an exact build reference resolves by one indexed identity seek,
    never by enumerating the provider's other live builds.

    The historical ``accepted_build_resolver.provider()`` this test exercised
    is gone (B2 noun removal); exact-build authoring survives through the
    current slot-binding path: ``resolve_slot_bindings`` seeks
    ``indexed_exact_provider`` by the requested build's exact identity, reads
    that one build, and fits its operation that serves the slot's capability --
    the same indexed-seek shape the old resolver guarded, just reached through
    Line/direct-run slot binding instead of Procedure authoring.
    """

    from cruxible_core.providers.operation_index import resolve_slot_bindings

    work = []
    for size in (20, 200):
        instance, providers = _population(tmp_path, package, size)
        target = providers[0]
        slots = {"compute": _compute_need()}
        requested = {"compute": target.identity.qualified}

        bound = resolve_slot_bindings(
            instance.connection, slots, requested, **_binding_readers(instance)
        )

        def read():
            _clear_binding_memos()
            resolved = resolve_slot_bindings(
                instance.connection, slots, requested, **_binding_readers(instance)
            )
            assert resolved["compute"].build.target == target.identity
            assert resolved["compute"].operation == "compute"
            carried = resolve_slot_bindings(
                instance.connection, slots, {}, previous=bound, **_binding_readers(instance)
            )
            assert carried == bound

        work.append(_work(instance, monkeypatch, read))
        instance.connection.close()
    print("work at 20/200 builds:", work)
    assert work[0] == work[1], work


def _compute_need():
    from cruxible_client.contracts.capabilities import capability_pin
    from cruxible_client.contracts.procedures.line_specs import SlotNeed
    from tests.support.operation_world import compute_capability

    found = compute_capability()
    return SlotNeed(pin=capability_pin(found), capability=found)


def _binding_readers(instance):
    from cruxible_core.providers.operation_index import (
        memoized_slot_fitter,
        tree_build_reader,
        tree_capability_side,
    )

    return {
        "fitter": memoized_slot_fitter(tree_capability_side(instance.tree)),
        "builds": tree_build_reader(instance.tree),
    }


def _clear_binding_memos():
    from cruxible_core.providers import operation_index

    operation_index._BUILDS.clear()  # noqa: SLF001
    operation_index._FITS.clear()  # noqa: SLF001


def _other_capability_population(tmp_path, count):
    """The one build serving ``test.compute`` and ``count`` builds each serving a
    capability of its own (``test.other.<n>``)."""

    from tests.support.operation_world import operation_build

    serving = operation_build(provider_id="serving-provider")
    others = tuple(
        operation_build(
            provider_id=f"other-provider-{index:03d}",
            operations=(_operation(serves=(f"test.other.{index:03d}",)),),
        )
        for index in range(count)
    )
    builds = (serving, *others)
    tree = SnapshotTree(
        {
            **contract_files(),
            **{provider_path(p.identity.name): render_provider(p) for p in builds},
        }
    )
    instance = _instance(tmp_path / f"others-{count}", tree)
    connection = instance.connection
    insert_members(connection, tree, instance.coordinate.git_object_format)
    insert_owners(
        connection, parsed=parse_static_owners(tree, accepted=instance.coordinate), blobs=tree
    )
    connection.executemany(
        "INSERT INTO provider_registration_order VALUES (?,'',?)",
        ((provider_path(p.identity.name), i + 1) for i, p in enumerate(builds)),
    )
    refresh_provider_heads(connection, tree)
    return instance, serving


def test_binding_a_slot_reads_nothing_of_providers_serving_other_capabilities(
    tmp_path, monkeypatch
):
    """Binding an unnamed slot seeks its capability's rows only: with 1 or 50 installed
    providers serving other capabilities, the counted work is the same (index rows
    returned, builds read, fits computed, SQLite steps and tree reads)."""

    from cruxible_core.providers.operation_index import BINDING_WORK, resolve_slot_bindings

    work = []
    for count in (1, 50):
        instance, serving = _other_capability_population(tmp_path, count)
        slots = {"compute": _compute_need()}

        def bind():
            _clear_binding_memos()
            before = dict(BINDING_WORK)
            resolved = resolve_slot_bindings(
                instance.connection, slots, {}, **_binding_readers(instance)
            )
            assert resolved["compute"].build.target == serving.identity
            counted.update({key: BINDING_WORK[key] - before[key] for key in BINDING_WORK})

        counted: dict[str, int] = {}
        reads, steps = _work(instance, monkeypatch, bind)
        work.append((counted, reads, steps))
        instance.connection.close()
    print("binding work with 1/50 other-capability providers:", work)
    assert work[0][0] == work[1][0] == {"candidates": 1, "builds": 1, "fits": 1}, work
    assert work[0][1:] == work[1][1:], work
