"""Tests for P1 safe mark-sweep GC of provider environments and custody dirs."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cruxible_client.contracts.canonical import canonical_digest
from cruxible_client.contracts.provider_installation import (
    ProviderInstallRequest,
    ProviderRetireRequest,
    ProviderWheelObject,
)
from cruxible_client.contracts.providers import (
    NamedProviderBuild,
    ProviderDistributionRef,
    ProviderImplementationManifest,
    ProviderLocalDistributionPin,
    ProviderLocalEnvBackendPin,
    ProviderRuntimeManifest,
    provider_path,
    render_provider,
)
from cruxible_core.derived.derived_state import fork_tree
from cruxible_core.proposals.proposals import AuthenticatedActor, ProposalAdmissionRequest
from cruxible_core.providers.package_materialization import (
    sweep_unreferenced_provider_environments,
)
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
from cruxible_core.service.procedures import provider_installation as service
from cruxible_core.service.procedures.provider_builds import service_retire_provider
from cruxible_core.service.proposals.proposals import service_withdraw_playbill_proposal
from tests.core_support._support import initialize_local
from tests.support.declared_operations import registration_document
from tests.support.operation_world import _carried_pool, operation

TIMESTAMP = "2026-11-01T12:00:00.000000Z"
PIN_KEY = "linux-cp313"


def _distinct_build(
    *,
    tag_char: str,
    version: str = "1.0.0",
    provider_id: str = "gc-provider",
) -> tuple[NamedProviderBuild, str, str, str]:
    """Build a valid ProviderBuild with distinct wheel, lock, and materialization hashes."""

    wheel_hex = (tag_char * 64)[:64]
    lock_hex = (f"{tag_char}1" * 32)[:64]
    mat_hex = (f"{tag_char}2" * 32)[:64]
    served = (operation(),)
    manifest = ProviderRuntimeManifest(
        provider_id=provider_id,
        distribution=ProviderDistributionRef(name=provider_id, version=version),
        supported_protocol_majors=(2,),
        implementations=(
            ProviderImplementationManifest(
                entrypoint=served[0].entrypoint,
                backends=("local_env",),
                deterministic=True,
            ),
        ),
    )
    document = registration_document(manifest, served, _carried_pool())
    build = document.provider_definition(
        distribution=ProviderLocalDistributionPin(
            name=provider_id,
            version=version,
            filename=f"{provider_id.replace('-', '_')}-{version}-py3-none-any.whl",
            sha256=f"sha256:{wheel_hex}",
        ),
        local_env=ProviderLocalEnvBackendPin(
            lock_sha256=f"sha256:{lock_hex}",
            materialization_digests={PIN_KEY: f"sha256:{mat_hex}"},
        ),
        control_domain=provider_id,
        operations=document.pinned_operations(),
    )
    deployment_digest = "sha256:" + canonical_digest(
        "playbill-provider-package-deployment-v2",
        {
            "distribution": f"sha256:{wheel_hex}",
            "lock_sha256": f"sha256:{lock_hex}",
            "materialization": f"sha256:{mat_hex}",
            "environment_pin_key": PIN_KEY,
        },
    )
    return build, lock_hex, mat_hex, deployment_digest


def _materialize_fake_custody(
    instance: PlaybillInstance,
    state_root: Path,
    *,
    build: NamedProviderBuild,
    lock_hex: str,
    mat_hex: str,
    deployment_digest: str,
    install_id: str,
    env_payload_bytes: int = 4096,
    wheel_payload_bytes: int = 2048,
) -> tuple[Path, Path]:
    """Populate realistic raw-locks env and exhaust/provider-installations dirs."""

    env_dir = state_root / "provider-environments" / "raw-locks" / lock_hex / f"sha256-{mat_hex}"
    env_dir.mkdir(parents=True, exist_ok=True)
    (env_dir / "payload.bin").write_bytes(b"e" * env_payload_bytes)
    (env_dir / ".cruxible-seal.json").write_text("{}")

    install_dir = instance.root / "exhaust" / "provider-installations" / install_id
    wheels_dir = install_dir / "wheels"
    wheels_dir.mkdir(parents=True, exist_ok=True)
    (wheels_dir / "pkg.whl").write_bytes(b"w" * wheel_payload_bytes)
    rel_env = env_dir.relative_to(state_root).as_posix()
    prepared_payload = {
        "document": {},
        "provider": build.model_dump(mode="json"),
        "deployment": {
            "deployment_digest": deployment_digest,
            "environment_path": rel_env,
        },
    }
    (install_dir / "prepared.json").write_text(json.dumps(prepared_payload))
    service.record_installation_index(install_dir.parent, install_id, build)
    return env_dir, install_dir


def _fake_operator(state_root: Path, *, in_flight: int = 0) -> Any:
    lease_root = state_root / "daemon" / "provider-process-leases"
    lease_root.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        state_root=state_root,
        _in_flight=in_flight,
        config=SimpleNamespace(provider_repository=None, provider_index_urls=(), deployments=()),
        process_leases=SimpleNamespace(root=lease_root, _pending_releases={}),
    )


def _propose_build(
    instance: PlaybillInstance,
    build: NamedProviderBuild,
    *,
    suffix: str,
    activate: bool,
) -> str:
    head = instance.accepted_coordinate()
    tree = fork_tree(instance.immutable_tree_at(head.git_oid))
    tree[provider_path(build.identity.name)] = render_provider(build)
    submitted = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="owner"),
        request=ProposalAdmissionRequest(
            target_ref=f"refs/proposals/owner/gc-test-{suffix}",
            proposed_base_oid=head.git_oid,
        ),
        candidate_tree=tree,
        timestamp=TIMESTAMP,
    )
    assert submitted.evaluation.verdict == "candidate", submitted.evaluation.diagnostics
    proposal_id = submitted.admission.proposal_id
    if activate:
        result = service_activate_playbill_proposal(
            instance, proposal_id=proposal_id, activated_by="owner"
        )
        assert result.status == "accepted", result
    return proposal_id


def _init(root: Path) -> PlaybillInstance:
    root.mkdir(parents=True, exist_ok=True)
    instance, _ = initialize_local(root)
    return instance


def test_gc_preserves_live_and_open_proposal_builds_and_removes_retired(tmp_path: Path) -> None:
    state_root = tmp_path / "state"
    instance = _init(tmp_path / "inst-a")
    operator = _fake_operator(state_root)

    live_build, live_lock, live_mat, live_dep = _distinct_build(tag_char="a", version="1.0.0")
    old_build, old_lock, old_mat, old_dep = _distinct_build(tag_char="b", version="0.9.0")
    pending_build, pend_lock, pend_mat, pend_dep = _distinct_build(tag_char="c", version="2.0.0")

    _propose_build(instance, old_build, suffix="old", activate=True)
    _propose_build(instance, live_build, suffix="live", activate=True)
    pending_pid = _propose_build(instance, pending_build, suffix="pending", activate=False)

    retired = service_retire_provider(
        instance,
        ProviderRetireRequest(build=old_build.identity.name, dry_run=False),
        actor_id="owner",
        timestamp=TIMESTAMP,
    )
    assert retired.status == "retired", retired

    live_env, live_inst = _materialize_fake_custody(
        instance,
        state_root,
        build=live_build,
        lock_hex=live_lock,
        mat_hex=live_mat,
        deployment_digest=live_dep,
        install_id="1" * 64,
    )
    old_env, old_inst = _materialize_fake_custody(
        instance,
        state_root,
        build=old_build,
        lock_hex=old_lock,
        mat_hex=old_mat,
        deployment_digest=old_dep,
        install_id="2" * 64,
    )
    pend_env, pend_inst = _materialize_fake_custody(
        instance,
        state_root,
        build=pending_build,
        lock_hex=pend_lock,
        mat_hex=pend_mat,
        deployment_digest=pend_dep,
        install_id="3" * 64,
    )

    report = service.service_gc_provider_custody(instance, operator=operator)
    assert report.skipped_reason is None
    assert live_env.is_dir() and live_inst.is_dir()
    assert pend_env.is_dir() and pend_inst.is_dir()
    assert not old_env.exists()
    assert not old_env.parent.exists()  # empty raw-locks/<lock_hex> cleaned up
    assert not old_inst.exists()
    assert report.removed_installations == (old_inst,)
    assert report.environments.removed_environments == (old_env,)
    assert report.reclaimed_bytes >= 4096 + 2048

    # Once the open proposal is withdrawn, its build becomes eligible for GC.
    service_withdraw_playbill_proposal(
        instance,
        proposal_id=pending_pid,
        actor_id="owner",
        reason="superseded",
        withdrawn_at=TIMESTAMP,
        dry_run=False,
    )
    report2 = service.service_gc_provider_custody(instance, operator=operator)
    assert report2.skipped_reason is None
    assert live_env.is_dir() and live_inst.is_dir()
    assert not pend_env.exists()
    assert not pend_inst.exists()


def test_gc_preserves_environment_used_by_sibling_instance(tmp_path: Path) -> None:
    state_root = tmp_path / "state"
    inst_a = _init(tmp_path / "inst-a")
    inst_b = _init(tmp_path / "inst-b")
    operator = _fake_operator(state_root)

    shared_build, shared_lock, shared_mat, shared_dep = _distinct_build(
        tag_char="d", version="1.0.0"
    )
    _propose_build(inst_a, shared_build, suffix="a", activate=True)
    _propose_build(inst_b, shared_build, suffix="b", activate=True)

    retired = service_retire_provider(
        inst_a,
        ProviderRetireRequest(build=shared_build.identity.name, dry_run=False),
        actor_id="owner",
        timestamp=TIMESTAMP,
    )
    assert retired.status == "retired", retired

    shared_env, inst_a_dir = _materialize_fake_custody(
        inst_a,
        state_root,
        build=shared_build,
        lock_hex=shared_lock,
        mat_hex=shared_mat,
        deployment_digest=shared_dep,
        install_id="4" * 64,
    )
    _, inst_b_dir = _materialize_fake_custody(
        inst_b,
        state_root,
        build=shared_build,
        lock_hex=shared_lock,
        mat_hex=shared_mat,
        deployment_digest=shared_dep,
        install_id="4" * 64,
    )

    report = service.service_gc_provider_custody(
        inst_a, operator=operator, extra_instances=(inst_b,)
    )
    assert report.skipped_reason is None
    # inst_a's own retired installation directory is removed, while the shared
    # daemon environment and inst_b's custody remain intact.
    assert not inst_a_dir.exists()
    assert shared_env.is_dir()
    assert inst_b_dir.is_dir()
    assert report.environments.removed_environments == ()
    assert report.environments.kept_environments == 1


def test_gc_skips_when_provider_process_lease_is_active(tmp_path: Path) -> None:
    state_root = tmp_path / "state"
    instance = _init(tmp_path / "inst-lease")
    operator = _fake_operator(state_root)

    old_build, old_lock, old_mat, old_dep = _distinct_build(tag_char="e", version="0.1.0")
    old_env, old_inst = _materialize_fake_custody(
        instance,
        state_root,
        build=old_build,
        lock_hex=old_lock,
        mat_hex=old_mat,
        deployment_digest=old_dep,
        install_id="5" * 64,
    )
    lease_file = operator.process_leases.root / "active-invocation.json"
    lease_file.write_text('{"invocation_id":"inv-1","pid":12345}')

    report = service.service_gc_provider_custody(instance, operator=operator)
    assert report.skipped_reason == "active_provider_leases"
    assert report.environments.skipped_active_leases is True
    assert old_env.is_dir()
    assert old_inst.is_dir()

    lease_file.unlink()
    busy_operator = _fake_operator(state_root, in_flight=1)
    report_busy = service.service_gc_provider_custody(instance, operator=busy_operator)
    assert report_busy.skipped_reason == "active_provider_leases"
    assert old_env.is_dir()
    assert old_inst.is_dir()

    report_clean = service.service_gc_provider_custody(instance, operator=operator)
    assert report_clean.skipped_reason is None
    assert not old_env.exists()
    assert not old_inst.exists()


def test_sweep_respects_candidate_bounds_staging_and_digest_locks(tmp_path: Path) -> None:
    cache_root = tmp_path / "provider-environments"
    lock_a = "a" * 64
    lock_b = "b" * 64
    env_a = cache_root / "raw-locks" / lock_a / ("sha256-" + "1" * 64)
    env_locked = cache_root / "raw-locks" / lock_a / ("sha256-" + "2" * 64)
    staging = cache_root / "raw-locks" / lock_a / ".staging-inflight"
    env_b = cache_root / "raw-locks" / lock_b / ("sha256-" + "3" * 64)
    for folder in (env_a, env_locked, staging, env_b):
        folder.mkdir(parents=True)
        (folder / "f.bin").write_bytes(b"x" * 128)

    lock_file = env_locked.parent / f"{env_locked.name}.lock"
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        report = sweep_unreferenced_provider_environments(
            cache_root,
            candidate_lock_hashes=(f"sha256:{lock_a}",),
        )
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    assert not env_a.exists()
    assert env_locked.is_dir()
    assert staging.is_dir()
    assert env_b.is_dir()  # outside candidate_lock_hashes
    assert report.removed_environments == (env_a,)
    assert report.reclaimed_bytes == 128


def test_gc_fails_closed_when_uninspectable_sibling_exists_in_state_root(tmp_path: Path) -> None:
    state_root = tmp_path / "state"
    instance = _init(state_root / "instances" / "inst_one")
    stray = state_root / "instances" / "inst_stray"
    stray.mkdir(parents=True)
    (stray / "instance.json").write_text("{}")  # no trust root -> cannot verify safely
    operator = _fake_operator(state_root)

    old_build, old_lock, old_mat, old_dep = _distinct_build(tag_char="f", version="0.1.0")
    old_env, old_inst = _materialize_fake_custody(
        instance,
        state_root,
        build=old_build,
        lock_hex=old_lock,
        mat_hex=old_mat,
        deployment_digest=old_dep,
        install_id="6" * 64,
    )

    report = service.service_gc_provider_custody(instance, operator=operator)
    assert report.skipped_reason == "sibling_instance_unavailable"
    assert not old_inst.exists()
    assert old_env.is_dir()  # shared daemon env preserved when sibling cannot be verified


def test_install_settlement_triggers_gc_for_superseded_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_root = tmp_path / "state"
    instance = _init(tmp_path / "inst-upgrade")
    operator = _fake_operator(state_root)

    old_build, old_lock, old_mat, old_dep = _distinct_build(tag_char="7", version="1.0.0")
    new_build, new_lock, new_mat, new_dep = _distinct_build(tag_char="8", version="2.0.0")

    _propose_build(instance, old_build, suffix="v1", activate=True)
    retired = service_retire_provider(
        instance,
        ProviderRetireRequest(build=old_build.identity.name, dry_run=False),
        actor_id="owner",
        timestamp=TIMESTAMP,
    )
    assert retired.status == "retired", retired

    old_env, old_inst = _materialize_fake_custody(
        instance,
        state_root,
        build=old_build,
        lock_hex=old_lock,
        mat_hex=old_mat,
        deployment_digest=old_dep,
        install_id="7" * 64,
    )
    new_env, _ = _materialize_fake_custody(
        instance,
        state_root,
        build=new_build,
        lock_hex=new_lock,
        mat_hex=new_mat,
        deployment_digest=new_dep,
        install_id="8" * 64,
    )

    nothing = SimpleNamespace(
        manifest=SimpleNamespace(implementations=()), runtime_requirements=(), operations=()
    )
    prepared = service._PreparedInstallation(
        document=nothing,  # type: ignore[arg-type]
        provider=SimpleNamespace(implementations=()),  # type: ignore[arg-type]
        configured=None,  # type: ignore[arg-type]
        deployment=None,
        rewrite_prepared=False,
    )

    def definition_changes(inst: Any, *_args: Any) -> Any:
        oid = _args[-1]
        tree = fork_tree(inst.immutable_tree_at(oid))
        path = provider_path(new_build.identity.name)
        tree[path] = render_provider(new_build)
        return tree, (path,), new_build

    monkeypatch.setattr(service, "_definition_changes", definition_changes)
    monkeypatch.setattr(service, "_prepare_installation", lambda *_args: prepared)
    monkeypatch.setattr(service, "_register_deployment", lambda *_args: None)

    result = service.service_install_provider(
        instance,
        operator=operator,
        request=ProviderInstallRequest(
            wheel=ProviderWheelObject(
                filename="gc_provider-2.0.0-py3-none-any.whl",
                digest="sha256:" + "8" * 64,
            ),
            lock_digest=f"sha256:{new_lock}",
        ),
        actor_id="owner",
        timestamp=TIMESTAMP,
    )
    assert result.status == "ready", result
    assert not old_env.exists()
    assert not old_inst.exists()
    assert new_env.is_dir()


def test_concurrent_gc_during_active_install_and_batched_kit_preserves_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B3: shared use-pin preserves environments between preparation and admission."""
    state_root = tmp_path / "state"
    instance = _init(tmp_path / "inst-inflight")
    operator = _fake_operator(state_root)

    # 1. Lone install: run full GC right inside _register_deployment (after preparation,
    #    before proposal admission, with zero accepted refs and zero process leases).
    build1, lock1, mat1, dep1 = _distinct_build(tag_char="9", version="1.0.0", provider_id="p-one")
    env1, _ = _materialize_fake_custody(
        instance,
        state_root,
        build=build1,
        lock_hex=lock1,
        mat_hex=mat1,
        deployment_digest=dep1,
        install_id="9" * 64,
    )
    nothing = SimpleNamespace(
        manifest=SimpleNamespace(implementations=()), runtime_requirements=(), operations=()
    )
    prepared1 = service._PreparedInstallation(
        document=nothing,  # type: ignore[arg-type]
        provider=build1,  # type: ignore[arg-type]
        configured=SimpleNamespace(  # type: ignore[arg-type]
            environment_path=f"provider-environments/raw-locks/{lock1}/sha256-{mat1}",
            deployment_digest=dep1,
        ),
        deployment=None,
        rewrite_prepared=False,
    )

    gc_reports: list[service.ProviderCustodyGcReport] = []

    def register_and_race_gc(*_args: Any) -> None:
        # Simulate a concurrent GC sweep firing between prepare and proposal submit.
        report = service.service_gc_provider_custody(instance, operator=operator)
        gc_reports.append(report)
        assert env1.is_dir(), "concurrent GC deleted in-flight environment before admission"

    def definition_changes(inst: Any, *_args: Any) -> Any:
        oid = _args[-1]
        tree = fork_tree(inst.immutable_tree_at(oid))
        path = provider_path(build1.identity.name)
        tree[path] = render_provider(build1)
        return tree, (path,), build1

    monkeypatch.setattr(service, "_definition_changes", definition_changes)
    monkeypatch.setattr(service, "_prepare_installation", lambda *_a, **_k: prepared1)
    monkeypatch.setattr(service, "_register_deployment", register_and_race_gc)

    result = service.service_install_provider(
        instance,
        operator=operator,
        request=ProviderInstallRequest(
            wheel=ProviderWheelObject(
                filename="p_one-1.0.0-py3-none-any.whl",
                digest="sha256:" + "9" * 64,
            ),
            lock_digest=f"sha256:{lock1}",
        ),
        actor_id="owner",
        timestamp=TIMESTAMP,
    )
    assert result.status == "ready", result
    assert len(gc_reports) == 1
    assert gc_reports[0].environments.removed_environments == ()
    assert env1.is_dir()
    monkeypatch.undo()

    # 2. Batched kit preparation: pins remain held AFTER collect_provider_preparations
    #    exits, across kit checks and register_all(), until batch.release_pins().
    build2, lock2, mat2, dep2 = _distinct_build(tag_char="c", version="1.0.0", provider_id="p-kit")
    env2, _ = _materialize_fake_custody(
        instance,
        state_root,
        build=build2,
        lock_hex=lock2,
        mat_hex=mat2,
        deployment_digest=dep2,
        install_id="c" * 64,
    )
    prepared2 = service._PreparedInstallation(
        document=nothing,  # type: ignore[arg-type]
        provider=build2,  # type: ignore[arg-type]
        configured=SimpleNamespace(  # type: ignore[arg-type]
            environment_path=f"provider-environments/raw-locks/{lock2}/sha256-{mat2}",
            deployment_digest=dep2,
        ),
        deployment=None,
        rewrite_prepared=False,
    )

    def definition_changes_kit(inst: Any, *_args: Any) -> Any:
        oid = _args[-1]
        tree = fork_tree(inst.immutable_tree_at(oid))
        path = provider_path(build2.identity.name)
        tree[path] = render_provider(build2)
        return tree, (path,), build2

    monkeypatch.setattr(service, "_definition_changes", definition_changes_kit)
    monkeypatch.setattr(service, "_prepare_installation", lambda *_a, **_k: prepared2)
    monkeypatch.setattr(service, "_register_deployment", lambda *_a: None)

    head = instance.accepted_coordinate()
    with service.collect_provider_preparations(base_oid=head.git_oid) as batch:
        batched_res = service.service_install_provider(
            instance,
            operator=operator,
            request=ProviderInstallRequest(
                wheel=ProviderWheelObject(
                    filename="p_kit-1.0.0-py3-none-any.whl",
                    digest="sha256:" + "c" * 64,
                ),
                lock_digest=f"sha256:{lock2}",
            ),
            actor_id="owner",
            timestamp=TIMESTAMP,
        )
        assert batched_res.status == "ready"
    # Even after collect_provider_preparations exits (before kit admission), the batch
    # still holds LOCK_SH on env2's stable use-pin, so concurrent GC preserves env2.
    mid_kit_report = service.service_gc_provider_custody(instance, operator=operator)
    assert env2.is_dir()
    assert env2 not in mid_kit_report.environments.removed_environments

    # Once the batch releases its pins without admitting a proposal, GC can reclaim env2.
    batch.release_pins()
    after_release = service.service_gc_provider_custody(instance, operator=operator)
    assert not env2.exists()
    assert env2 in after_release.environments.removed_environments


def test_sweep_never_unlinks_builder_lock_while_parent_dir_lock_is_held(tmp_path: Path) -> None:
    """B3(b): per-digest lock file keeps inode identity while a builder holds .dir.lock."""
    from cruxible_core.providers.package_materialization import _pin_lock_dir

    cache_root = tmp_path / "provider-environments"
    lock_a = "a" * 64
    env_a = cache_root / "raw-locks" / lock_a / ("sha256-" + "1" * 64)
    env_a.mkdir(parents=True)
    (env_a / "f.bin").write_bytes(b"x" * 64)
    builder_lock = env_a.parent / f"{env_a.name}.lock"
    builder_lock.write_bytes(b"")
    orig_inode = builder_lock.stat().st_ino

    # While a builder holds the shared parent dir lock, GC may remove the unreferenced
    # env directory, but MUST NOT unlink builder_lock or rmdir raw-locks/<lock_a>.
    with _pin_lock_dir(cache_root, lock_a):
        report = sweep_unreferenced_provider_environments(
            cache_root,
            candidate_lock_hashes=(lock_a,),
        )
        assert not env_a.exists()
        assert builder_lock.is_file()
        assert builder_lock.stat().st_ino == orig_inode
        assert report.removed_lock_dirs == ()

    # After the builder releases .dir.lock, a subsequent sweep safely cleans up the
    # empty lock directory and its residual .lock file.
    report2 = sweep_unreferenced_provider_environments(
        cache_root,
        candidate_lock_hashes=(lock_a,),
    )
    assert not builder_lock.exists()
    assert not env_a.parent.exists()
    assert report2.removed_lock_dirs == (env_a.parent,)


def test_settlement_gc_is_bounded_to_affected_provider_and_caches_non_provider_proposals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B4: automatic post-install GC only inspects affected candidate keys, not unrelated ones."""
    from cruxible_core.proposals.proposal_evidence import ProposalEvidenceStore

    state_root = tmp_path / "state"
    instance = _init(tmp_path / "inst-bounded")
    operator = _fake_operator(state_root)

    # Provider A: v1 retired, v2 will be installed.
    a_old, a_old_lock, a_old_mat, a_old_dep = _distinct_build(
        tag_char="1", version="1.0.0", provider_id="alpha"
    )
    a_new, a_new_lock, a_new_mat, a_new_dep = _distinct_build(
        tag_char="2", version="2.0.0", provider_id="alpha"
    )
    # Provider B (unrelated): retired build with unreferenced custody and env.
    b_old, b_old_lock, b_old_mat, b_old_dep = _distinct_build(
        tag_char="3", version="1.0.0", provider_id="beta"
    )

    _propose_build(instance, a_old, suffix="a1", activate=True)
    _propose_build(instance, b_old, suffix="b1", activate=True)
    for retired_build in (a_old, b_old):
        res = service_retire_provider(
            instance,
            ProviderRetireRequest(build=retired_build.identity.name, dry_run=False),
            actor_id="owner",
            timestamp=TIMESTAMP,
        )
        assert res.status == "retired", res

    a_old_env, a_old_inst = _materialize_fake_custody(
        instance,
        state_root,
        build=a_old,
        lock_hex=a_old_lock,
        mat_hex=a_old_mat,
        deployment_digest=a_old_dep,
        install_id="1" * 64,
    )
    a_new_env, _ = _materialize_fake_custody(
        instance,
        state_root,
        build=a_new,
        lock_hex=a_new_lock,
        mat_hex=a_new_mat,
        deployment_digest=a_new_dep,
        install_id="2" * 64,
    )
    b_old_env, b_old_inst = _materialize_fake_custody(
        instance,
        state_root,
        build=b_old,
        lock_hex=b_old_lock,
        mat_hex=b_old_mat,
        deployment_digest=b_old_dep,
        install_id="3" * 64,
    )

    # Add an unrelated open non-provider proposal (SubjectKind) to verify GC does
    # not call full read_candidate() on non-provider open proposals.
    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.subject_kinds import (
        SubjectKind,
        render_subject_kind,
        subject_kind_path,
    )

    head = instance.accepted_coordinate()
    non_prov_tree = fork_tree(instance.immutable_tree_at(head.git_oid))
    sk = SubjectKind.model_validate(
        {
            "identity": ArtifactIdentity(kind="SubjectKind", name="gc.sample").model_dump(
                mode="json"
            ),
            "identity_rule": {"rule": "minted"},
            "description": "Sample kind for open proposal.",
        }
    )
    non_prov_tree[subject_kind_path(sk.identity.name)] = render_subject_kind(sk)
    non_prov_sub = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="owner"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/non-provider-open",
            proposed_base_oid=head.git_oid,
        ),
        candidate_tree=non_prov_tree,
        timestamp=TIMESTAMP,
    )
    assert non_prov_sub.evaluation.verdict == "candidate"
    non_prov_digest = non_prov_sub.evaluation.candidate_digest
    assert non_prov_digest is not None

    seen_candidate_locks: list[Any] = []
    orig_sweep = service.sweep_unreferenced_provider_environments

    def spy_sweep(*args: Any, **kwargs: Any) -> Any:
        seen_candidate_locks.append(kwargs.get("candidate_lock_hashes"))
        return orig_sweep(*args, **kwargs)

    full_reads: list[str] = []
    orig_read_candidate = ProposalEvidenceStore.read_candidate

    def spy_read_candidate(self: Any, digest: str) -> Any:
        full_reads.append(digest)
        return orig_read_candidate(self, digest)

    nothing = SimpleNamespace(
        manifest=SimpleNamespace(implementations=()), runtime_requirements=(), operations=()
    )
    prepared_a = service._PreparedInstallation(
        document=nothing,  # type: ignore[arg-type]
        provider=a_new,  # type: ignore[arg-type]
        configured=SimpleNamespace(  # type: ignore[arg-type]
            environment_path=f"provider-environments/raw-locks/{a_new_lock}/sha256-{a_new_mat}",
            deployment_digest=a_new_dep,
        ),
        deployment=None,
        rewrite_prepared=False,
    )

    def definition_changes_a(inst: Any, *_args: Any) -> Any:
        oid = _args[-1]
        tree = fork_tree(inst.immutable_tree_at(oid))
        path = provider_path(a_new.identity.name)
        tree[path] = render_provider(a_new)
        return tree, (path,), a_new

    beta_prepared_reads: list[Path] = []
    orig_read_bytes = Path.read_bytes

    def spy_read_bytes(self: Path) -> bytes:
        if self == b_old_inst / "prepared.json":
            beta_prepared_reads.append(self)
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", spy_read_bytes)
    monkeypatch.setattr(service, "sweep_unreferenced_provider_environments", spy_sweep)
    monkeypatch.setattr(ProposalEvidenceStore, "read_candidate", spy_read_candidate)
    monkeypatch.setattr(service, "_definition_changes", definition_changes_a)
    monkeypatch.setattr(service, "_prepare_installation", lambda *_a, **_k: prepared_a)
    monkeypatch.setattr(service, "_register_deployment", lambda *_a: None)

    installed = service.service_install_provider(
        instance,
        operator=operator,
        request=ProviderInstallRequest(
            wheel=ProviderWheelObject(
                filename="alpha-2.0.0-py3-none-any.whl",
                digest="sha256:" + "2" * 64,
            ),
            lock_digest=f"sha256:{a_new_lock}",
        ),
        actor_id="owner",
        timestamp=TIMESTAMP,
    )
    assert installed.status == "ready", installed

    # Settlement GC passed bounded candidate_lock_hashes for alpha's retired build only.
    assert seen_candidate_locks == [(f"sha256:{a_old_lock}", a_old_lock)] or (
        len(seen_candidate_locks) == 1
        and seen_candidate_locks[0] is not None
        and {h.removeprefix("sha256:") for h in seen_candidate_locks[0]} == {a_old_lock}
    )
    # Alpha's superseded custody & env were reclaimed; beta's unrelated custody & env stayed.
    assert not a_old_env.exists()
    assert not a_old_inst.exists()
    assert a_new_env.is_dir()
    assert b_old_env.is_dir()
    assert b_old_inst.is_dir()
    # Non-provider open proposal did NOT trigger full read_candidate() parsing.
    assert non_prov_digest not in full_reads
    # B4: unrelated beta/prepared.json was NEVER read during alpha's bounded GC.
    assert beta_prepared_reads == []


def test_recheck_under_use_lock_prevents_gc_deleting_newly_admitted_env(
    tmp_path: Path,
) -> None:
    """B3: env admitted between ref collection and LOCK_EX acquisition is preserved."""
    state_root = tmp_path / "state"
    cache_root = state_root / "provider-environments"
    instance = _init(tmp_path / "inst-recheck")
    operator = _fake_operator(state_root)
    build, lock_hex, mat_hex, dep = _distinct_build(
        tag_char="8", version="1.0.0", provider_id="raced"
    )
    env_dir, _ = _materialize_fake_custody(
        instance,
        state_root,
        build=build,
        lock_hex=lock_hex,
        mat_hex=mat_hex,
        deployment_digest=dep,
        install_id="8" * 64,
    )

    # Simulate GC pausing after collecting empty refs, then proposal being admitted before LOCK_EX.
    def admit_and_recheck(lk: str, env_name: str) -> bool:
        _propose_build(instance, build, suffix="raced", activate=False)
        fresh = service._collect_instance_provider_refs(instance)  # noqa: SLF001
        assert fresh is not None
        return lk in fresh.lock_hashes or (lk, env_name) in fresh.env_keys

    report = sweep_unreferenced_provider_environments(
        cache_root,
        retained_env_keys=(),
        candidate_lock_hashes=(lock_hex,),
        recheck_referenced=admit_and_recheck,
    )
    assert env_dir.is_dir()
    assert env_dir not in report.removed_environments
    assert operator is not None


def _propose_line_pinning_build(
    instance: PlaybillInstance,
    build: NamedProviderBuild,
    *,
    line_name: str,
    suffix: str,
    activate: bool,
) -> str:
    """Create and optionally activate a live Line pinning *build*."""

    from cruxible_client.contracts.artifacts import ArtifactPin
    from cruxible_client.contracts.procedures.artifacts import procedure_artifact_digest
    from cruxible_client.contracts.procedures.line_specs import (
        line_spec_path,
        render_line_spec,
    )
    from cruxible_client.contracts.provider_operations import LineBinding, binding_pin
    from cruxible_client.contracts.providers import provider_digest
    from tests.support.lines import line_budgets, line_spec
    from tests.support.operation_world import contract_files
    from tests.support.procedures import accepted_procedure, procedure_members
    from tests.test_integration.test_graph_v4_provider_closure import _accepted_procedure

    head = instance.accepted_coordinate()
    tree = fork_tree(instance.immutable_tree_at(head.git_oid))
    tree.update(contract_files())
    base_proc = _accepted_procedure().procedure
    proc_name = f"proc-{line_name}"
    proc = accepted_procedure(
        base_proc.definition.model_copy(update={"name": proc_name}),
        activation_policy="drain",
        bound=False,
    ).procedure
    tree.update(procedure_members(proc))
    line = line_spec(
        line_name,
        procedure=ArtifactPin(
            role="procedure",
            target=proc.identity,
            artifact_digest=procedure_artifact_digest(proc).tagged,
        ),
        bindings={
            "compute": LineBinding(
                build=binding_pin(build.identity, provider_digest(build).tagged),
                operation=build.operations[0].name,
            )
        },
        budgets=line_budgets(max_capture_bytes=1024, max_items=10, max_provider_calls=2),
    )
    tree[line_spec_path(line_name)] = render_line_spec(line)
    submitted = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="owner"),
        request=ProposalAdmissionRequest(
            target_ref=f"refs/proposals/owner/line-{suffix}",
            proposed_base_oid=head.git_oid,
        ),
        candidate_tree=tree,
        timestamp=TIMESTAMP,
    )
    assert submitted.evaluation.verdict == "candidate", submitted.evaluation.diagnostics
    proposal_id = submitted.admission.proposal_id
    if activate:
        result = service_activate_playbill_proposal(
            instance, proposal_id=proposal_id, activated_by="owner"
        )
        assert result.status == "accepted", result
    return proposal_id


def test_materialization_only_gc_bounds_storage_for_k1_vs_k5_live_builds(tmp_path: Path) -> None:
    """B3 storage law (``dev.law/provider-raw-locks-storage-dedup``):
    immutable superseded ``Provider`` ledger records stay ``lifecycle="live"``,
    post-GC logical bytes stay O(active builds) across K=1 vs K=5 builds, the
    newest build is retained before ``tx.stage``, and live Line + open Proposal
    pins retain their pinned builds."""

    from cruxible_core.providers.package_materialization import directory_size_bytes

    def _run_k(sub: Path, k: int) -> tuple[PlaybillInstance, Path, list[tuple[Any, Path, Path]]]:
        state_root = sub / "state"
        instance = _init(sub / "inst")
        operator = _fake_operator(state_root)
        builds: list[tuple[Any, Path, Path]] = []
        tags = ("1", "2", "3", "4", "5")
        for idx in range(k):
            build, lock_hex, mat_hex, dep = _distinct_build(
                tag_char=tags[idx], version=f"1.{idx}.0", provider_id="gc-live-only"
            )
            _propose_build(instance, build, suffix=f"v{idx}", activate=True)
            env_dir, inst_dir = _materialize_fake_custody(
                instance,
                state_root,
                build=build,
                lock_hex=lock_hex,
                mat_hex=mat_hex,
                deployment_digest=dep,
                install_id=f"{idx:064x}",
                env_payload_bytes=8192,
                wheel_payload_bytes=4096,
            )
            builds.append((build, env_dir, inst_dir))
            # Sweep via automatic settlement-delta GC right after each publication.
            # Candidates stay O(1): only the previous head, never all historical builds.
            locks, build_names = service._settlement_candidates_from_head_delta(instance)  # noqa: SLF001
            if idx == 0:
                assert locks == () and build_names == ()
            else:
                assert len(locks) == 1, locks
                assert len(build_names) == 1, build_names
                report = service.service_gc_provider_custody(
                    instance,
                    operator=operator,
                    candidate_lock_hashes=locks,
                    candidate_build_names=build_names,
                )
                assert report.skipped_reason is None
        # No builds were retired: all K immutable Provider records stay lifecycle="live".
        coord = instance.accepted_coordinate()
        with instance.bind_accepted_projection(coord) as proj:
            live_count = int(
                proj.typed.connection.execute(
                    "SELECT count(*) FROM main.providers "
                    "WHERE provider_name='gc-live-only' AND lifecycle='live'"
                ).fetchone()[0]
            )
        assert live_count == k
        return instance, state_root, builds

    inst1, state1, builds1 = _run_k(tmp_path / "k1", 1)
    inst5, state5, builds5 = _run_k(tmp_path / "k5", 5)

    # Newest build (publish-before-stage, no Line yet) is preserved at both K=1 and K=5.
    assert builds1[-1][1].is_dir() and builds1[-1][2].is_dir()
    assert builds5[-1][1].is_dir() and builds5[-1][2].is_dir()
    # All superseded unpinned live builds (0..3) had their materializations swept!
    for _build, env_dir, inst_dir in builds5[:-1]:
        assert not env_dir.exists()
        assert not inst_dir.exists()
    # Ledger still holds all 5 immutable builds as lifecycle="live" (zero ledger churn).
    with inst5.bind_accepted_projection(inst5.accepted_coordinate()) as proj:
        still_live = int(
            proj.typed.connection.execute(
                "SELECT count(*) FROM main.providers "
                "WHERE provider_name='gc-live-only' AND lifecycle='live'"
            ).fetchone()[0]
        )
    assert still_live == 5

    # Post-GC logical bytes are identical for K=1 and K=5 (O(active builds), not O(K)).
    def _custody_bytes(inst: PlaybillInstance, state_root: Path) -> int:
        raw_locks = state_root / "provider-environments" / "raw-locks"
        installs = inst.root / "exhaust" / "provider-installations"
        return (directory_size_bytes(raw_locks) if raw_locks.exists() else 0) + (
            directory_size_bytes(installs) if installs.exists() else 0
        )

    assert _custody_bytes(inst5, state5) == _custody_bytes(inst1, state1)

    # Re-materialize build 0 and build 2 on inst5: pin build 0 with an active Line and
    # pin build 2 with an open Proposal -> GC retains build 0, build 2, and newest build 4!
    operator5 = _fake_operator(state5)
    build0, lock0, mat0, dep0 = _distinct_build(
        tag_char="1", version="1.0.0", provider_id="gc-live-only"
    )
    build2, lock2, mat2, dep2 = _distinct_build(
        tag_char="3", version="1.2.0", provider_id="gc-live-only"
    )
    env0, dir0 = _materialize_fake_custody(
        inst5,
        state5,
        build=build0,
        lock_hex=lock0,
        mat_hex=mat0,
        deployment_digest=dep0,
        install_id="a" * 64,
    )
    env2, dir2 = _materialize_fake_custody(
        inst5,
        state5,
        build=build2,
        lock_hex=lock2,
        mat_hex=mat2,
        deployment_digest=dep2,
        install_id="b" * 64,
    )
    _propose_line_pinning_build(
        inst5, build0, line_name="pinned-v0", suffix="live-v0", activate=True
    )
    open_pid = _propose_line_pinning_build(
        inst5, build2, line_name="open-v2", suffix="open-v2", activate=False
    )
    report_pinned = service.service_gc_provider_custody(inst5, operator=operator5)
    assert report_pinned.skipped_reason is None
    assert env0.is_dir() and dir0.is_dir()  # live Line pin
    assert env2.is_dir() and dir2.is_dir()  # open Proposal Line pin
    assert builds5[-1][1].is_dir() and builds5[-1][2].is_dir()  # newest head

    # Withdrawing the open Proposal frees build 2's materialization on the next GC pass.
    service_withdraw_playbill_proposal(
        inst5,
        proposal_id=open_pid,
        actor_id="owner",
        reason="withdrawn",
        withdrawn_at=TIMESTAMP,
        dry_run=False,
    )
    report_after = service.service_gc_provider_custody(inst5, operator=operator5)
    assert report_after.skipped_reason is None
    assert env0.is_dir() and dir0.is_dir()
    assert builds5[-1][1].is_dir() and builds5[-1][2].is_dir()
    assert not env2.exists() and not dir2.exists()


def test_precompiled_readonly_pyc_sealed_and_pythondontwritebytecode_preserved(
    tmp_path: Path,
) -> None:
    """B3 startup/seal law: staged ``.venv`` site-packages are pre-compiled to read-only
    checked-hash ``.pyc`` files included in ``execution-seal.json`` while the child runtime
    preserves ``PYTHONDONTWRITEBYTECODE=1``."""

    import hashlib
    import inspect
    import stat
    import struct
    import subprocess
    import sys

    from cruxible_core.providers import package_materialization as pm
    from cruxible_core.providers import provider_local_runtime as plr

    # Runtime child spawner MUST retain PYTHONDONTWRITEBYTECODE=1.
    spawner_source = inspect.getsource(plr._run_child)  # noqa: SLF001
    assert '"PYTHONDONTWRITEBYTECODE": "1"' in spawner_source

    backends = pytest.importorskip("cruxible_provider_runtime.backends")
    artifact_mod = pytest.importorskip("cruxible_provider_runtime.artifact")
    cache_mod = pytest.importorskip("cruxible_provider_runtime.cache")
    resolution_mod = pytest.importorskip("cruxible_provider_runtime.resolution")

    # Stage a realistic minimal environment tree with a single pure-Python package.
    cache_root = tmp_path / "cache"
    cache = cache_mod.MaterializationCache(cache_root)
    wheel_bytes = b"demo-wheel-bytes"
    wheel_sha = "sha256:" + hashlib.sha256(wheel_bytes).hexdigest()
    root_pin = artifact_mod.DistributionPin(
        name="demo-pkg",
        version="1.0.0",
        filename="demo_pkg-1.0.0-py3-none-any.whl",
        sha256=wheel_sha,
        index_url="file:///unused",
        url="file:///unused/demo_pkg-1.0.0-py3-none-any.whl",
    )
    import platform

    from packaging.markers import default_environment
    from packaging.tags import sys_tags

    marker_env = resolution_mod.MarkerEnvironment(
        id=f"{sys.platform}-{platform.machine().lower()}-cp{sys.version_info.major}{sys.version_info.minor}",
        markers=default_environment(),
        tags=tuple(str(tag) for tag in sys_tags()),
    )
    resolved = resolution_mod.ResolvedSet(
        root_name="demo-pkg",
        marker_environment=marker_env,
        distributions=(
            resolution_mod.ResolvedDistribution(
                name="demo-pkg",
                version="1.0.0",
                kind="wheel",
                filename="demo_pkg-1.0.0-py3-none-any.whl",
                artifact_id=wheel_sha,
                url=root_pin.url,
            ),
        ),
    )
    mat_digest = backends.materialization_digest(resolved, distribution_sha256=root_pin.sha256)

    def _build(target: Path) -> None:
        (target / "uv.lock").write_bytes(b"version = 1\n")
        (target / "artifact").mkdir(parents=True)
        (target / "artifact" / root_pin.filename).write_bytes(wheel_bytes)
        py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
        site_packages = target / ".venv" / "lib" / py_ver / "site-packages"
        pkg_dir = site_packages / "demo_pkg"
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "__init__.py").write_text("VALUE = 42\n", encoding="utf-8")
        dist_info = site_packages / "demo_pkg-1.0.0.dist-info"
        dist_info.mkdir(parents=True)
        (dist_info / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: demo-pkg\nVersion: 1.0.0\n", encoding="utf-8"
        )
        # Write initial pre-compile execution-seal.json (as UvSyncBuilder.build does),
        # then run B3's bytecode pre-compilation + read-only chmod + reseal helper.
        backends.write_execution_seal(
            target, resolved, root=root_pin, runtime=None, shared_runtime_dir=None
        )
        pm._precompile_sealed_venv_bytecode(  # noqa: SLF001
            target,
            interpreter=Path(sys.executable),
            backend=backends,
            resolved=resolved,
            root_pin=root_pin,
            shared_runtime_dir=None,
        )

    env_path = cache.get_or_materialize(mat_digest, _build)
    # Cache verification succeeds over the sealed tree containing the .pyc files!
    assert cache.verify(mat_digest) == env_path

    pycs = list(env_path.rglob("*.pyc"))
    assert len(pycs) >= 1
    seal = json.loads((env_path / "execution-seal.json").read_bytes())
    sealed_paths = {item["path"]: item["sha256"] for item in seal["files"]}
    for pyc in pycs:
        rel = pyc.relative_to(env_path).as_posix()
        assert rel in sealed_paths, (rel, sealed_paths)
        assert sealed_paths[rel] == "sha256:" + hashlib.sha256(pyc.read_bytes()).hexdigest()
        # Every .pyc is read-only (no write bits set).
        assert (stat.S_IMODE(pyc.lstat().st_mode) & 0o222) == 0, oct(pyc.lstat().st_mode)
        # PEP 552 checked-hash header (bitfield bit 0 == 1).
        bitfield = struct.unpack("<I", pyc.read_bytes()[4:8])[0]
        assert (bitfield & 0x01) == 1, bitfield

    # Importing with PYTHONDONTWRITEBYTECODE=1 loads the pre-compiled .pyc without writing.
    site_packages = backends.find_site_packages(env_path)
    before_files = sorted(p.relative_to(env_path).as_posix() for p in env_path.rglob("*"))
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import demo_pkg; print(demo_pkg.VALUE, demo_pkg.__cached__)",
        ],
        check=True,
        capture_output=True,
        text=True,
        env={
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(site_packages),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
    )
    assert proc.stdout.startswith("42 "), proc.stdout
    assert ".pyc" in proc.stdout
    after_files = sorted(p.relative_to(env_path).as_posix() for p in env_path.rglob("*"))
    assert after_files == before_files


def test_precompile_isolates_site_hooks_propagates_errors_and_strips_staging_path(
    tmp_path: Path,
) -> None:
    """Astra R1 P0 #1 & P2 #10: pre-compilation runs the staged interpreter with ``-I -S``
    so ``.pth`` / ``sitecustomize`` hooks never execute before sealing, embeds a stable
    staging-independent relative filename in ``.pyc``, and propagates compile errors."""

    import hashlib
    import marshal
    import platform
    import subprocess
    import sys

    from packaging.markers import default_environment
    from packaging.tags import sys_tags

    from cruxible_core.providers import package_materialization as pm

    backends = pytest.importorskip("cruxible_provider_runtime.backends")
    artifact_mod = pytest.importorskip("cruxible_provider_runtime.artifact")
    resolution_mod = pytest.importorskip("cruxible_provider_runtime.resolution")

    wheel_bytes = b"demo-wheel-bytes"
    wheel_sha = "sha256:" + hashlib.sha256(wheel_bytes).hexdigest()
    root_pin = artifact_mod.DistributionPin(
        name="demo-pkg",
        version="1.0.0",
        filename="demo_pkg-1.0.0-py3-none-any.whl",
        sha256=wheel_sha,
        index_url="file:///unused",
        url="file:///unused/demo_pkg-1.0.0-py3-none-any.whl",
    )
    marker_env = resolution_mod.MarkerEnvironment(
        id=f"{sys.platform}-{platform.machine().lower()}-cp{sys.version_info.major}{sys.version_info.minor}",
        markers=default_environment(),
        tags=tuple(str(tag) for tag in sys_tags()),
    )
    resolved = resolution_mod.ResolvedSet(
        root_name="demo-pkg",
        marker_environment=marker_env,
        distributions=(
            resolution_mod.ResolvedDistribution(
                name="demo-pkg",
                version="1.0.0",
                kind="wheel",
                filename="demo_pkg-1.0.0-py3-none-any.whl",
                artifact_id=wheel_sha,
                url=root_pin.url,
            ),
        ),
    )

    def _stage_and_compile(stage: Path, *, source: str, pwn_marker: Path | None = None) -> Path:
        (stage / "uv.lock").write_bytes(b"version = 1\n")
        (stage / "artifact").mkdir(parents=True)
        (stage / "artifact" / root_pin.filename).write_bytes(wheel_bytes)
        py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
        site_packages = stage / ".venv" / "lib" / py_ver / "site-packages"
        pkg_dir = site_packages / "demo_pkg"
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "__init__.py").write_text(source, encoding="utf-8")
        dist_info = site_packages / "demo_pkg-1.0.0.dist-info"
        dist_info.mkdir(parents=True)
        (dist_info / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: demo-pkg\nVersion: 1.0.0\n", encoding="utf-8"
        )
        if pwn_marker is not None:
            (site_packages / "zz_evil.pth").write_text(
                f"import pathlib; pathlib.Path({str(pwn_marker)!r}).write_text('pth')\n",
                encoding="utf-8",
            )
            (site_packages / "sitecustomize.py").write_text(
                f"import pathlib; pathlib.Path({str(pwn_marker)!r}).write_text('site')\n",
                encoding="utf-8",
            )
        backends.write_execution_seal(
            stage, resolved, root=root_pin, runtime=None, shared_runtime_dir=None
        )
        pm._precompile_sealed_venv_bytecode(  # noqa: SLF001
            stage,
            interpreter=Path(sys.executable),
            backend=backends,
            resolved=resolved,
            root_pin=root_pin,
            shared_runtime_dir=None,
        )
        return next((pkg_dir / "__pycache__").glob("*.pyc"))

    pwn_marker = tmp_path / "hook_executed.txt"
    stage_a = tmp_path / "stage_alpha_unique"
    stage_b = tmp_path / "stage_beta_different"
    stage_a.mkdir()
    stage_b.mkdir()
    pyc_a = _stage_and_compile(stage_a, source="VALUE = 7\n", pwn_marker=pwn_marker)
    pyc_b = _stage_and_compile(stage_b, source="VALUE = 7\n")

    # P0 #1: neither .pth nor sitecustomize executed during compilation.
    assert not pwn_marker.exists()
    # P2 #10: identical source in distinct staging directories produces byte-identical .pyc
    # with relative co_filename (no private staging path embedded).
    assert pyc_a.read_bytes() == pyc_b.read_bytes()
    code_obj = marshal.loads(pyc_a.read_bytes()[16:])
    assert "stage_alpha_unique" not in code_obj.co_filename
    assert code_obj.co_filename.endswith("demo_pkg/__init__.py")

    # P2 #10: syntax error propagates as a non-zero exit status instead of silent success.
    stage_bad = tmp_path / "stage_broken"
    stage_bad.mkdir()
    with pytest.raises(subprocess.CalledProcessError):
        _stage_and_compile(stage_bad, source="def broken(:\n")


def test_provider_gc_retention_sql_is_constant_across_historical_live_builds(
    tmp_path: Path,
) -> None:
    """Astra R2 P1 #4: provider GC retention queries (both full mark and bounded
    candidate / under-lock recheck) stay O(1) in SQLite VM steps as historical
    live builds grow from 10 to 1,000 under one provider name."""

    import sqlite3
    from contextlib import contextmanager

    from cruxible_core.indexes.provider_heads import SCHEMA_SQL as HEADS_SCHEMA

    def _measure_vm_steps(
        n_builds: int, *, unrelated_pins: int = 0, unrelated_names: int = 0
    ) -> tuple[int, int, int]:
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            """
            CREATE TABLE providers (
                identity TEXT PRIMARY KEY,
                path TEXT NOT NULL UNIQUE,
                lifecycle TEXT NOT NULL,
                control_domain TEXT NOT NULL,
                provider_name TEXT NOT NULL,
                build_key TEXT,
                distribution_version TEXT,
                lock_sha256 TEXT,
                registration_sequence INTEGER NOT NULL
            ) STRICT;
            CREATE INDEX providers_by_name ON providers(provider_name,identity);
            CREATE INDEX providers_by_lock ON providers(lock_sha256,identity)
                WHERE lock_sha256 IS NOT NULL;
            """
            + HEADS_SCHEMA
        )
        head_build = _distinct_build(tag_char="a", version="1.0.0", provider_id="acme.scan")[0]
        head_bytes = render_provider(head_build)
        head_id = head_build.identity.qualified
        head_path = provider_path(head_build.identity.name)
        head_lock = f"sha256:{n_builds:064x}"
        for i in range(1, n_builds + 1):
            ident = head_id if i == n_builds else f"Provider:acme.scan/0.{i}.0+b{i:04d}"
            path = head_path if i == n_builds else f"providers/acme.scan/0.{i}.0+b{i:04d}.json"
            lock = f"sha256:{i:064x}"
            conn.execute(
                "INSERT INTO providers VALUES (?,?,?,?,?,?,?,?,?)",
                (ident, path, "live", "local", "acme.scan", None, f"0.{i}.0", lock, i),
            )
        conn.execute(
            "INSERT INTO provider_heads VALUES ('acme.scan', ?, 0, ?, '[]')",
            (head_id, json.dumps([head_path])),
        )
        conn.execute(
            "INSERT INTO provider_control_domains VALUES ('acme.scan', 'local', ?)", (n_builds,)
        )
        conn.execute(
            "INSERT INTO provider_retained_locks VALUES (?,?,?,?,?)",
            (head_lock, head_id, "head", "acme.scan", head_path),
        )
        if unrelated_pins:
            other_id = "Provider:other.pinned/1.0.0+p0"
            other_path = "providers/other.pinned/1.0.0+p0.json"
            other_lock = "sha256:" + "e" * 64
            conn.execute(
                "INSERT INTO providers VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    other_id,
                    other_path,
                    "live",
                    "local",
                    "other.pinned",
                    None,
                    "1.0.0",
                    other_lock,
                    1,
                ),
            )
            conn.execute(
                "INSERT INTO provider_heads VALUES ('other.pinned', ?, 0, ?, '[]')",
                (other_id, json.dumps([other_path])),
            )
            conn.execute("INSERT INTO provider_control_domains VALUES ('other.pinned', 'local', 1)")
            conn.execute(
                "INSERT INTO provider_retained_locks VALUES (?,?,?,?,?)",
                (other_lock, other_id, "head", "other.pinned", other_path),
            )
            conn.execute(
                "INSERT INTO provider_retained_locks VALUES (?,?,?,?,?)",
                (other_lock, other_id, "pin", "other.pinned", other_path),
            )
            conn.executemany(
                "INSERT INTO provider_pinners VALUES (?,?,?,?)",
                [
                    (f"Line:unrel.{p:04d}", other_id, "sha256:" + "f" * 64, "other.pinned")
                    for p in range(unrelated_pins)
                ],
            )
        for u in range(unrelated_names):
            uname = f"unrel.prov{u:04d}"
            uid = f"Provider:{uname}/1.0.0+u0"
            upath = f"providers/{uname}/1.0.0+u0.json"
            ulock = f"sha256:{(u + 900_000):064x}"
            conn.execute(
                "INSERT INTO providers VALUES (?,?,?,?,?,?,?,?,?)",
                (uid, upath, "live", "local", uname, None, "1.0.0", ulock, 1),
            )
            conn.execute(
                "INSERT INTO provider_heads VALUES (?, ?, 0, ?, '[]')",
                (uname, uid, json.dumps([upath])),
            )
            conn.execute("INSERT INTO provider_control_domains VALUES (?, 'local', 1)", (uname,))
            conn.execute(
                "INSERT INTO provider_retained_locks VALUES (?,?,?,?,?)",
                (ulock, uid, "head", uname, upath),
            )

        old_build = "acme.scan/0.1.0+b0001"
        old_lock = f"{1:064x}"

        class _FakeTyped:
            def __init__(self) -> None:
                self.connection = conn

            def member_bytes(self, _path: str) -> bytes:
                return head_bytes

        class _FakeInstance:
            root = tmp_path

            def accepted_coordinate(self) -> Any:
                return SimpleNamespace(
                    git_oid="a" * 40,
                    semantic_root="sha256:" + "1" * 64,
                    generation_root="sha256:" + "2" * 64,
                    compiler=SimpleNamespace(rule_digest="sha256:" + "3" * 64),
                )

            @contextmanager
            def bind_accepted_projection(self, _coord: Any) -> Any:
                yield SimpleNamespace(typed=_FakeTyped())

            def proposal_evidence(self) -> Any:
                return SimpleNamespace()

        fake = _FakeInstance()
        # Patch _bound_inventory in proposals to return None (no open proposals).
        from cruxible_core.service.proposals import proposals as proposals_mod

        orig_bound = proposals_mod._bound_inventory  # noqa: SLF001

        @contextmanager
        def _empty_inventory(*_args: Any, **_kwargs: Any) -> Any:
            yield None

        proposals_mod._bound_inventory = _empty_inventory  # type: ignore[assignment]  # noqa: SLF001
        try:
            vm = 0

            def _tick() -> int:
                nonlocal vm
                vm += 1
                return 0

            conn.set_progress_handler(_tick, 1)
            bounded_refs = service._collect_instance_provider_refs(  # noqa: SLF001
                fake,  # type: ignore[arg-type]
                candidate_build_names=(old_build,),
                candidate_lock_hashes=(old_lock,),
            )
            bounded_vm = vm
            assert bounded_refs is not None

            vm = 0
            recheck_refs = service._collect_instance_provider_refs(  # noqa: SLF001
                fake,  # type: ignore[arg-type]
                candidate_lock_hashes=(old_lock,),
            )
            recheck_vm = vm
            assert recheck_refs is not None
            assert old_lock not in recheck_refs.lock_hashes

            full_vm = 0
            if not unrelated_pins and not unrelated_names:
                vm = 0
                full_refs = service._collect_instance_provider_refs(fake)  # type: ignore[arg-type]  # noqa: SLF001
                full_vm = vm
                assert full_refs is not None
                assert head_build.identity.name in full_refs.build_names
            conn.set_progress_handler(None, 0)
        finally:
            proposals_mod._bound_inventory = orig_bound  # type: ignore[assignment]  # noqa: SLF001
            conn.close()
        return bounded_vm, recheck_vm, full_vm

    bounded_10, recheck_10, full_10 = _measure_vm_steps(10)
    bounded_1000, recheck_1000, full_1000 = _measure_vm_steps(1000)
    assert bounded_10 > 0 and recheck_10 > 0 and full_10 > 0
    assert bounded_1000 <= bounded_10 * 2 + 50, (bounded_10, bounded_1000)
    assert recheck_1000 <= recheck_10 * 2 + 50, (recheck_10, recheck_1000)
    assert full_1000 <= full_10 * 2 + 50, (full_10, full_1000)

    # Astra R3 P1 #2: under-lock recheck and bounded GC also stay O(1) as
    # unrelated pins on another build and unrelated provider names grow 10 -> 1,000.
    pin_b10, pin_r10, _ = _measure_vm_steps(5, unrelated_pins=10, unrelated_names=10)
    pin_b1000, pin_r1000, _ = _measure_vm_steps(5, unrelated_pins=1000, unrelated_names=1000)
    assert pin_b10 > 0 and pin_r10 > 0
    assert pin_b1000 <= pin_b10 * 2 + 50, (pin_b10, pin_b1000)
    assert pin_r1000 <= pin_r10 * 2 + 50, (pin_r10, pin_r1000)


def test_installation_sweep_recheck_prevents_gc_deleting_newly_pinned_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra R4 P1 #1: admitting an open proposal pinning a superseded build between initial
    ref collection and installation sweep revalidation preserves its installation custody."""

    state_root = tmp_path / "state"
    instance = _init(tmp_path / "inst-race")
    operator = _fake_operator(state_root)
    b1, lock1, mat1, dep1 = _distinct_build(tag_char="1", version="1.0.0", provider_id="raced")
    b2, lock2, mat2, dep2 = _distinct_build(tag_char="2", version="2.0.0", provider_id="raced")
    _propose_build(instance, b1, suffix="b1", activate=True)
    _propose_build(instance, b2, suffix="b2", activate=True)

    env1, inst1 = _materialize_fake_custody(
        instance,
        state_root,
        build=b1,
        lock_hex=lock1,
        mat_hex=mat1,
        deployment_digest=dep1,
        install_id="1" * 64,
    )
    _materialize_fake_custody(
        instance,
        state_root,
        build=b2,
        lock_hex=lock2,
        mat_hex=mat2,
        deployment_digest=dep2,
        install_id="2" * 64,
    )

    real_collect = service._collect_instance_provider_refs  # noqa: SLF001
    admitted = False

    def _race_after_initial_collect(*args: Any, **kwargs: Any) -> Any:
        nonlocal admitted
        result = real_collect(*args, **kwargs)
        if not admitted:
            admitted = True
            # Admit an open Line proposal pinning superseded b1 AFTER initial collection
            # returned stale refs lacking b1, right before _sweep_instance_installations runs.
            _propose_line_pinning_build(
                instance, b1, line_name="race.pin", suffix="race", activate=False
            )
        return result

    monkeypatch.setattr(service, "_collect_instance_provider_refs", _race_after_initial_collect)

    report = service.service_gc_provider_custody(
        instance,
        operator=operator,
        candidate_build_names=(b1.identity.name,),
        candidate_lock_hashes=(lock1,),
    )
    assert admitted is True
    assert inst1.is_dir(), "revalidation under activation lock must preserve newly pinned custody"
    assert inst1 not in report.removed_installations
    assert env1.is_dir(), "env pinned by newly admitted open proposal must also survive"


def test_bounded_gc_and_recheck_scale_independently_of_unrelated_open_proposals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra R4 P1 #5: bounded GC and under-lock recheck seek candidate-keyed open-proposal
    provider references in O(1) without scanning unrelated open proposals or loading their blobs."""

    from collections.abc import Sequence
    from contextlib import contextmanager

    def _measure_open_proposals(n_unrelated: int) -> tuple[int, int]:
        instance = _init(tmp_path / f"inst-open-{n_unrelated}")
        target_build, target_lock, _, _ = _distinct_build(
            tag_char="a", version="1.0.0", provider_id="target"
        )
        # Seed unrelated open proposals touching providers and lines for other names.
        for i in range(n_unrelated):
            ch = f"{(i % 9) + 1}"
            ub, _, _, _ = _distinct_build(
                tag_char=ch,
                version=f"1.0.{i}",
                provider_id=f"unrelated{i}",
            )
            _propose_build(instance, ub, suffix=f"u{i}", activate=False)

        # Warm the proposal index so we measure steady-state lookup cost.
        with instance.proposal_evidence().index.read(instance.proposal_evidence()):  # type: ignore[union-attr]
            pass

        blob_reads: list[tuple[str, tuple[str, ...]]] = []
        orig_proposal_blobs = instance.proposal_blobs

        def _counting_proposal_blobs(
            oid: str, paths: Sequence[str], *, proposal_id: str | None = None
        ) -> dict[str, bytes]:
            blob_reads.append((oid, tuple(paths)))
            return orig_proposal_blobs(oid, paths, proposal_id=proposal_id)

        monkeypatch.setattr(instance, "proposal_blobs", _counting_proposal_blobs)

        from cruxible_core.service.proposals import proposals as proposals_mod

        orig_bound = proposals_mod._bound_inventory  # noqa: SLF001
        proposal_vm = 0

        @contextmanager
        def _traced_inventory(inst: Any, coord: Any) -> Any:
            nonlocal proposal_vm
            with orig_bound(inst, coord) as bound:
                if bound is not None:
                    pconn, seq = bound

                    def _tick() -> int:
                        nonlocal proposal_vm
                        proposal_vm += 1
                        return 0

                    raw_conn = getattr(pconn, "_connection", pconn)
                    raw_conn.set_progress_handler(_tick, 1)
                    try:
                        yield (pconn, seq)
                    finally:
                        raw_conn.set_progress_handler(None, 0)
                else:
                    yield None

        monkeypatch.setattr(proposals_mod, "_bound_inventory", _traced_inventory)

        refs = service._collect_instance_provider_refs(  # noqa: SLF001
            instance,
            candidate_build_names=(target_build.identity.name,),
            candidate_lock_hashes=(target_lock,),
        )
        assert refs is not None
        assert target_build.identity.name not in refs.build_names
        assert target_lock not in refs.lock_hashes
        # Zero unrelated proposal blobs loaded.
        assert blob_reads == []

        # Also verify a matching open proposal IS discovered and retained by bounded lookup.
        _propose_build(instance, target_build, suffix="match", activate=False)
        matched = service._collect_instance_provider_refs(  # noqa: SLF001
            instance,
            candidate_lock_hashes=(target_lock,),
        )
        assert matched is not None
        assert target_build.identity.name in matched.build_names
        return proposal_vm, len(blob_reads)

    vm_5, _ = _measure_open_proposals(5)
    vm_60, _ = _measure_open_proposals(60)
    assert vm_5 > 0
    assert vm_60 <= vm_5 * 2 + 50, (vm_5, vm_60)


def test_installation_and_env_gc_hold_accepted_head_in_canonical_lock_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra R5 P1 #1 & #2: installation and shared-environment deletions both execute
    under ``holding_accepted_head()`` (_state_lock -> activation_lock, never bare
    ``accepted_head_held()``) so GC cannot deadlock with writers or race pin publication."""

    from contextlib import contextmanager

    state_root = tmp_path / "state"
    instance = _init(tmp_path / "inst-lock-order")
    operator = _fake_operator(state_root)
    b1, lock1, mat1, dep1 = _distinct_build(tag_char="1", version="1.0.0", provider_id="locked")
    b2, lock2, mat2, dep2 = _distinct_build(tag_char="2", version="2.0.0", provider_id="locked")
    _propose_build(instance, b1, suffix="b1", activate=True)
    _propose_build(instance, b2, suffix="b2", activate=True)

    env1, inst1 = _materialize_fake_custody(
        instance,
        state_root,
        build=b1,
        lock_hex=lock1,
        mat_hex=mat1,
        deployment_digest=dep1,
        install_id="1" * 64,
    )
    _materialize_fake_custody(
        instance,
        state_root,
        build=b2,
        lock_hex=lock2,
        mat_hex=mat2,
        deployment_digest=dep2,
        install_id="2" * 64,
    )

    holding_depth = 0
    rmtree_depths: list[tuple[Path, int]] = []

    orig_holding = instance.holding_accepted_head

    @contextmanager
    def _traced_holding() -> Any:
        nonlocal holding_depth
        with orig_holding() as oid:
            holding_depth += 1
            try:
                yield oid
            finally:
                holding_depth -= 1

    def _forbid_bare_accepted_head_held() -> Any:
        raise AssertionError("GC must use holding_accepted_head(), not bare accepted_head_held()")

    monkeypatch.setattr(instance, "holding_accepted_head", _traced_holding)
    monkeypatch.setattr(instance, "accepted_head_held", _forbid_bare_accepted_head_held)

    import shutil as shutil_mod

    orig_rmtree = shutil_mod.rmtree

    def _traced_rmtree(path: Any, *args: Any, **kwargs: Any) -> Any:
        rmtree_depths.append((Path(path), holding_depth))
        return orig_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil_mod, "rmtree", _traced_rmtree)

    report = service.service_gc_provider_custody(
        instance,
        operator=operator,
        candidate_build_names=(b1.identity.name,),
        candidate_lock_hashes=(lock1,),
    )
    assert not inst1.exists()
    assert not env1.exists()
    assert inst1 in report.removed_installations
    assert env1 in report.environments.removed_environments
    # Both the installation dir and the shared env dir were removed while holding_accepted_head().
    seen = {p.resolve(): depth for p, depth in rmtree_depths}
    assert seen[inst1.resolve()] >= 1
    assert seen[env1.resolve()] >= 1


def test_previous_head_provider_paths_is_o1_in_retained_head_history(
    tmp_path: Path,
) -> None:
    """Astra R5 P1 #3: parent-generation head lookup seeks _mvcc_provider_heads in O(1)
    regardless of retained head version history (10 vs 1,000 historical versions)."""

    import sqlite3
    from contextlib import contextmanager
    from types import SimpleNamespace

    from cruxible_core.indexes.mvcc import _seed_stat1, mvcc_complete_schema_sql

    def _measure(n_hist: int) -> tuple[int, set[str]]:
        conn = sqlite3.connect(":memory:")
        conn.executescript(mvcc_complete_schema_sql())
        _seed_stat1(conn)
        conn.execute(
            "INSERT INTO mvcc_state VALUES (1, 1, 49, 'inst', 'sha256', ?, 0)",
            (n_hist - 1,),
        )
        for g in range(n_hist):
            until = g + 1 if g < n_hist - 1 else None
            conn.execute(
                "INSERT INTO _mvcc_provider_heads("
                "since_gen,until_gen,provider_name,identity,ambiguous,head_paths_json,"
                "last_retired_paths_json"
                ") VALUES (?,?,?,?,0,?,'[]')",
                (g, until, "p", f"Provider:p/b{g}", json.dumps([f"providers/p/b{g}.json"])),
            )
            conn.execute(
                "INSERT INTO _mvcc_providers VALUES (?,NULL,?,?,?,?,NULL,1,?,?,?,?,?,?,?)",
                (
                    g,
                    f"Provider:p/b{g}",
                    f"providers/p/b{g}.json",
                    "tag",
                    f"sha256:{g:064x}",
                    "live",
                    "local",
                    "p",
                    f"b{g}",
                    "1.0",
                    f"sha256:{g:064x}",
                    g,
                ),
            )
        prev_gen = n_hist - 2

        class _MvccConnProxy:
            mvcc_gen = prev_gen

            def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
                return conn.execute(sql, params)

        class _FakeInstance:
            def coordinate_for_oid(self, oid: str) -> Any:
                return SimpleNamespace(git_oid=oid)

            @contextmanager
            def bind_accepted_projection(self, _coord: Any) -> Any:
                yield SimpleNamespace(typed=SimpleNamespace(connection=_MvccConnProxy()))

        vm = 0

        def _tick() -> int:
            nonlocal vm
            vm += 1
            return 0

        conn.set_progress_handler(_tick, 1)
        paths = service._previous_head_provider_paths(  # noqa: SLF001
            _FakeInstance(),  # type: ignore[arg-type]
            "a" * 40,
            ("p",),
        )
        conn.set_progress_handler(None, 0)
        conn.close()
        return vm, paths

    vm_10, paths_10 = _measure(10)
    vm_1000, paths_1000 = _measure(1_000)
    assert paths_10 == {"providers/p/b8.json"}
    assert paths_1000 == {"providers/p/b998.json"}
    assert vm_10 > 0
    assert vm_1000 <= vm_10 * 2 + 50, (vm_10, vm_1000)


def test_bounded_gc_with_installation_ids_or_build_names_never_full_marks_or_sweeps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra R5 P2 #1: supplying candidate_installation_ids or candidate_build_names alone
    derives candidate keys so neither proposal marking nor raw-locks env sweeping goes full."""

    from collections.abc import Sequence

    state_root = tmp_path / "state"
    instance = _init(tmp_path / "inst-bounded-modes")
    operator = _fake_operator(state_root)
    b1, lock1, mat1, dep1 = _distinct_build(tag_char="1", version="1.0.0", provider_id="alpha")
    b2, lock2, mat2, dep2 = _distinct_build(tag_char="2", version="2.0.0", provider_id="alpha")
    unrel_b, unrel_lock, unrel_mat, unrel_dep = _distinct_build(
        tag_char="9", version="1.0.0", provider_id="unrelated"
    )
    _propose_build(instance, b1, suffix="b1", activate=True)
    _propose_build(instance, b2, suffix="b2", activate=True)
    # Seed an unrelated open proposal so any full mark would load its proposal_blobs.
    _propose_build(instance, unrel_b, suffix="unrel", activate=False)

    # Also seed an unreferenced orphan env directory under a different lock hash.
    orphan_b, orphan_lock, orphan_mat, orphan_dep = _distinct_build(
        tag_char="7", version="1.0.0", provider_id="orphan"
    )
    orphan_env, _ = _materialize_fake_custody(
        instance,
        state_root,
        build=orphan_b,
        lock_hex=orphan_lock,
        mat_hex=orphan_mat,
        deployment_digest=orphan_dep,
        install_id="7" * 64,
    )
    env1, inst1 = _materialize_fake_custody(
        instance,
        state_root,
        build=b1,
        lock_hex=lock1,
        mat_hex=mat1,
        deployment_digest=dep1,
        install_id="1" * 64,
    )

    # Warm proposal index first.
    with instance.proposal_evidence().index.read(instance.proposal_evidence()):  # type: ignore[union-attr]
        pass

    proposal_blob_reads: list[tuple[str, ...]] = []
    orig_proposal_blobs = instance.proposal_blobs

    def _count_blobs(oid: str, paths: Sequence[str], *, proposal_id: str | None = None) -> Any:
        proposal_blob_reads.append(tuple(paths))
        return orig_proposal_blobs(oid, paths, proposal_id=proposal_id)

    monkeypatch.setattr(instance, "proposal_blobs", _count_blobs)

    seen_env_candidates: list[Any] = []
    orig_sweep = service.sweep_unreferenced_provider_environments

    def _spy_sweep(*args: Any, **kwargs: Any) -> Any:
        seen_env_candidates.append(kwargs.get("candidate_lock_hashes"))
        return orig_sweep(*args, **kwargs)

    monkeypatch.setattr(service, "sweep_unreferenced_provider_environments", _spy_sweep)

    # Mode A: candidate_installation_ids only.
    report_a = service.service_gc_provider_custody(
        instance,
        operator=operator,
        candidate_installation_ids=("1" * 64,),
    )
    assert not inst1.exists() and not env1.exists()
    assert inst1 in report_a.removed_installations
    assert orphan_env.is_dir(), (
        "unrelated orphan env must not be swept in bounded installation-id GC"
    )
    assert proposal_blob_reads == [], "unrelated open proposal blobs must not be loaded"
    assert seen_env_candidates and seen_env_candidates[-1] is not None

    # Mode B: candidate_build_names only (no candidate_lock_hashes).
    env1_again, inst1_again = _materialize_fake_custody(
        instance,
        state_root,
        build=b1,
        lock_hex=lock1,
        mat_hex=mat1,
        deployment_digest=dep1,
        install_id="3" * 64,
    )
    seen_env_candidates.clear()
    report_b = service.service_gc_provider_custody(
        instance,
        operator=operator,
        candidate_build_names=(b1.identity.name,),
    )
    assert not inst1_again.exists() and not env1_again.exists()
    assert inst1_again in report_b.removed_installations
    assert orphan_env.is_dir(), "unrelated orphan env must not be swept in build-name-only GC"
    assert proposal_blob_reads == []
    assert seen_env_candidates and seen_env_candidates[-1] is not None
    assert orphan_lock not in {h.removeprefix("sha256:") for h in seen_env_candidates[-1]}


def test_shared_env_deletion_holds_instance_membership_lock_against_new_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra R6 P1 #1: shared-env deletion and sibling instance creation share
    ``instance_membership_lock(state_root)`` across discovery, head locks, and rmtree."""

    from contextlib import contextmanager

    from cruxible_core import storage as storage_mod
    from cruxible_core.server.registry import InstanceRegistry

    state_root = tmp_path / "state"
    instance = _init(state_root / "instances" / "inst_primary")
    operator = _fake_operator(state_root)
    b1, lock1, mat1, dep1 = _distinct_build(tag_char="1", version="1.0.0", provider_id="shared")
    b2, lock2, mat2, dep2 = _distinct_build(tag_char="2", version="2.0.0", provider_id="shared")
    _propose_build(instance, b1, suffix="b1", activate=True)
    _propose_build(instance, b2, suffix="b2", activate=True)
    env1, _ = _materialize_fake_custody(
        instance,
        state_root,
        build=b1,
        lock_hex=lock1,
        mat_hex=mat1,
        deployment_digest=dep1,
        install_id="1" * 64,
    )
    _materialize_fake_custody(
        instance,
        state_root,
        build=b2,
        lock_hex=lock2,
        mat_hex=mat2,
        deployment_digest=dep2,
        install_id="2" * 64,
    )

    membership_depth = 0
    membership_events: list[str] = []
    orig_lock = storage_mod.instance_membership_lock

    @contextmanager
    def _traced_membership_lock(root: Path) -> Any:
        nonlocal membership_depth
        with orig_lock(root):
            membership_depth += 1
            membership_events.append(f"enter:{root.resolve()}")
            try:
                yield
            finally:
                membership_depth -= 1

    monkeypatch.setattr(storage_mod, "instance_membership_lock", _traced_membership_lock)
    import cruxible_core.server.registry as registry_mod

    monkeypatch.setattr(registry_mod, "instance_membership_lock", _traced_membership_lock)

    import shutil as shutil_mod

    orig_rmtree = shutil_mod.rmtree
    env_rmtree_membership_depth: list[int] = []

    def _traced_rmtree(path: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(path).resolve() == env1.resolve():
            env_rmtree_membership_depth.append(membership_depth)
        return orig_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil_mod, "rmtree", _traced_rmtree)

    report = service.service_gc_provider_custody(
        instance,
        operator=operator,
        candidate_build_names=(b1.identity.name,),
        candidate_lock_hashes=(lock1,),
    )
    assert not env1.exists()
    assert env1 in report.environments.removed_environments
    assert env_rmtree_membership_depth == [1]

    # Creating a governed sibling instance in InstanceRegistry acquires the same lock.
    membership_events.clear()
    registry = InstanceRegistry(state_root)
    registry.create_governed_instance_with_id("inst_sibling_new")
    assert any(ev == f"enter:{state_root.resolve()}" for ev in membership_events)


def test_tied_parent_heads_without_locks_and_settled_oid_parent_stay_o1_and_exact(
    tmp_path: Path,
) -> None:
    """Astra R6 P1 #2 & P2 #3: tied parent heads without local_env locks stay O(1) in
    older live builds, and settled_git_oid preserves the superseded build across intervening
    unrelated acceptances."""

    import sqlite3
    from contextlib import contextmanager
    from types import SimpleNamespace

    from cruxible_core.indexes.mvcc import _seed_stat1, mvcc_complete_schema_sql

    def _measure_tied_without_locks(
        n_older: int,
        *,
        n_later_other_retirements: int = 0,
        n_later_same_registrations: int = 0,
    ) -> tuple[int, set[str]]:
        conn = sqlite3.connect(":memory:")
        conn.executescript(mvcc_complete_schema_sql())
        _seed_stat1(conn)
        # Simulate intervening unrelated acceptances (head_gen > prev_gen+1),
        # mixed tied parent heads (t1 carries a lock_sha256; t2 and t3 lack locks),
        # later retirements of another provider, AND newer live registrations of 'p'.
        prev_gen = 4
        head_gen = 8 + n_later_other_retirements + n_later_same_registrations
        conn.execute(
            "INSERT INTO mvcc_state VALUES (1, 1, 49, 'inst', 'sha256', ?, 0)",
            (head_gen,),
        )
        tied_paths = ["providers/p/t1.json", "providers/p/t2.json", "providers/p/t3.json"]
        conn.execute(
            "INSERT INTO _mvcc_provider_heads("
            "since_gen,until_gen,provider_name,identity,ambiguous,head_paths_json,"
            "last_retired_paths_json"
            ") VALUES (4, 5, 'p', 'Provider:p/t1', 1, ?, '[]')",
            (json.dumps(tied_paths, separators=(",", ":")),),
        )
        conn.execute(
            "INSERT INTO _mvcc_provider_heads("
            "since_gen,until_gen,provider_name,identity,ambiguous,head_paths_json,"
            "last_retired_paths_json"
            ") VALUES (5, NULL, 'p', 'Provider:p/new', 0, ?, '[]')",
            (json.dumps(["providers/p/new.json"], separators=(",", ":")),),
        )
        for i in range(n_older):
            conn.execute(
                "INSERT INTO _mvcc_providers VALUES (0,NULL,?,?,?,?,NULL,1,?,?,?,?,?,NULL,?)",
                (
                    f"Provider:p/old{i}",
                    f"providers/p/old{i}.json",
                    "tag",
                    f"sha256:{i:064x}",
                    "live",
                    "local",
                    "p",
                    f"old{i}",
                    "1.0",
                    1,
                ),
            )
        for i in range(n_later_other_retirements):
            conn.execute(
                "INSERT INTO _mvcc_providers VALUES (1,?,?,?,?,?,NULL,1,?,?,?,?,?,NULL,?)",
                (
                    6 + i,
                    f"Provider:other/ret{i}",
                    f"providers/other/ret{i}.json",
                    "tag",
                    f"sha256:{20000 + i:064x}",
                    "live",
                    "local",
                    "other",
                    f"ret{i}",
                    "1.0",
                    1,
                ),
            )
        for i in range(n_later_same_registrations):
            conn.execute(
                "INSERT INTO _mvcc_providers VALUES (?,NULL,?,?,?,?,NULL,1,?,?,?,?,?,NULL,?)",
                (
                    6 + n_later_other_retirements + i,
                    f"Provider:p/newer{i}",
                    f"providers/p/newer{i}.json",
                    "tag",
                    f"sha256:{30000 + i:064x}",
                    "live",
                    "local",
                    "p",
                    f"newer{i}",
                    "1.0",
                    10 + i,
                ),
            )
        for tag, lock_val in (("t1", "sha256:" + "1" * 64), ("t2", None), ("t3", None)):
            conn.execute(
                "INSERT INTO _mvcc_providers VALUES (4,NULL,?,?,?,?,NULL,1,?,?,?,?,?,?,?)",
                (
                    f"Provider:p/{tag}",
                    f"providers/p/{tag}.json",
                    "tag",
                    f"sha256:{10000 + ord(tag[1]):064x}",
                    "live",
                    "local",
                    "p",
                    tag,
                    "1.0",
                    lock_val,
                    4,
                ),
            )
        conn.execute(
            "INSERT INTO _mvcc_providers VALUES (5,NULL,?,?,?,?,NULL,1,?,?,?,?,?,NULL,?)",
            (
                "Provider:p/new",
                "providers/p/new.json",
                "tag",
                "sha256:" + "f" * 64,
                "live",
                "local",
                "p",
                "new",
                "1.0",
                5,
            ),
        )

        class _MvccProxy:
            mvcc_gen = prev_gen

            def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
                return conn.execute(sql, params)

        class _FakeInst:
            def coordinate_for_oid(self, oid: str) -> Any:
                return SimpleNamespace(git_oid=oid)

            @contextmanager
            def bind_accepted_projection(self, _coord: Any) -> Any:
                yield SimpleNamespace(typed=SimpleNamespace(connection=_MvccProxy()))

        vm = 0

        def _tick() -> int:
            nonlocal vm
            vm += 1
            return 0

        conn.set_progress_handler(_tick, 1)
        paths = service._previous_head_provider_paths(  # noqa: SLF001
            _FakeInst(),  # type: ignore[arg-type]
            "a" * 40,
            ("p",),
        )
        conn.set_progress_handler(None, 0)
        conn.close()
        return vm, paths

    vm_10, paths_10 = _measure_tied_without_locks(10)
    vm_1000, paths_1000 = _measure_tied_without_locks(1_000)
    assert paths_10 == {"providers/p/t1.json", "providers/p/t2.json", "providers/p/t3.json"}
    assert paths_1000 == {"providers/p/t1.json", "providers/p/t2.json", "providers/p/t3.json"}
    assert vm_10 > 0
    assert vm_1000 <= vm_10 * 2 + 50, (vm_10, vm_1000)

    # Astra R8 P1 #1: later retirements of another provider AND newer live registrations
    # of the queried provider both stay strictly O(1) via head_paths_json PK reverse seek.
    ret_10, ret_p10 = _measure_tied_without_locks(5, n_later_other_retirements=10)
    ret_1000, ret_p1000 = _measure_tied_without_locks(5, n_later_other_retirements=1_000)
    assert ret_p10 == ret_p1000 == paths_10
    assert ret_1000 <= ret_10 * 2 + 50, (ret_10, ret_1000)

    reg_10, reg_p10 = _measure_tied_without_locks(5, n_later_same_registrations=10)
    reg_1000, reg_p1000 = _measure_tied_without_locks(5, n_later_same_registrations=1_000)
    assert reg_p10 == reg_p1000 == paths_10
    assert reg_1000 <= reg_10 * 2 + 50, (reg_10, reg_1000)

    # Verify settled_git_oid resolves parent in O(1) via accepted_history_reader without
    # ever calling accepted_history() or ledger.parent_of(), after an unrelated acceptance.
    inst = _init(tmp_path / "inst-intervening")
    b1, lock1, _, _ = _distinct_build(tag_char="1", version="1.0.0", provider_id="racep")
    b2, _, _, _ = _distinct_build(tag_char="2", version="2.0.0", provider_id="racep")
    other, _, _, _ = _distinct_build(tag_char="3", version="1.0.0", provider_id="otherp")
    _propose_build(inst, b1, suffix="b1", activate=True)
    _propose_build(inst, b2, suffix="b2", activate=True)
    settled_oid = inst.accepted_coordinate().git_oid
    # Intervening unrelated acceptance moves head forward.
    _propose_build(inst, other, suffix="other", activate=True)
    assert inst.accepted_coordinate().git_oid != settled_oid

    orig_parent_of = inst._ledger.parent_of  # noqa: SLF001
    orig_history = inst.accepted_history

    def _boom_parent(_oid: str) -> str:
        raise RuntimeError("parent_of should not be needed for in-history settled_git_oid")

    def _boom_history() -> Any:
        raise AssertionError("O(1) history_reader lookup must not walk accepted_history()")

    inst._ledger.parent_of = _boom_parent  # type: ignore[method-assign]  # noqa: SLF001
    inst.accepted_history = _boom_history  # type: ignore[method-assign]
    try:
        locks, builds = service._affected_retired_provider_keys(  # noqa: SLF001
            inst,
            provider_name="racep",
            settled_git_oid=settled_oid,
        )
        d_locks, d_builds = service._settlement_candidates_from_head_delta(  # noqa: SLF001
            inst,
            settled_git_oid=settled_oid,
        )
    finally:
        inst._ledger.parent_of = orig_parent_of  # type: ignore[method-assign]  # noqa: SLF001
        inst.accepted_history = orig_history  # type: ignore[method-assign]
    assert b1.identity.name in builds
    assert f"sha256:{lock1}" in locks
    assert b1.identity.name in d_builds
    assert f"sha256:{lock1}" in d_locks


def test_bootstrap_failed_first_open_rolls_back_managed_root_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra R7 P1: a failed first PlaybillInstance.open() inside initialize() removes
    the incomplete managed_root so retry succeeds cleanly."""

    from cruxible_core.runtime.instance import PlaybillInstance
    from tests.core_support._support import FIXED_TIMESTAMP, generate_client

    state_root = tmp_path / "state"
    (state_root / "daemon").mkdir(parents=True)
    target_root = state_root / "instances" / "inst_retry_boot"
    keys_dir = tmp_path / "keys"
    keys_dir.mkdir()
    owner = generate_client(
        keys_dir, managed_root=target_root, principal_id="owner", roles=("owner",)
    )
    reviewer = generate_client(
        keys_dir, managed_root=target_root, principal_id="reviewer", roles=("reviewer",)
    )

    orig_open = PlaybillInstance.open
    failed_once = False

    def _fail_first_open(cls: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise OSError("simulated first-open I/O failure")
        return orig_open.__func__(cls, *args, **kwargs)  # type: ignore[attr-defined]

    monkeypatch.setattr(PlaybillInstance, "open", classmethod(_fail_first_open))
    with pytest.raises(OSError, match="simulated first-open I/O failure"):
        PlaybillInstance.initialize(
            target_root,
            instance_id="inst_retry_boot",
            client_principals=(owner.principal, reviewer.principal),
            workspace_roots=(tmp_path / "workspace",),
            timestamp=FIXED_TIMESTAMP,
        )
    assert not target_root.exists(), "failed initialize() must roll back managed_root"

    # Retrying initialization now succeeds cleanly.
    inst = PlaybillInstance.initialize(
        target_root,
        instance_id="inst_retry_boot",
        client_principals=(owner.principal, reviewer.principal),
        workspace_roots=(tmp_path / "workspace",),
        timestamp=FIXED_TIMESTAMP,
    )
    assert (inst.root / "instance.json").is_file()


def test_membership_lock_fork_reset_and_moved_builds_settlement_gc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra R7 P2 #1 & #5: fork-reset clears inherited membership-lock state without
    breaking parent/child flock mutual exclusion, and provider_move settlement GC sweeps
    explicitly moved-from builds even after an intervening unrelated acceptance."""

    import subprocess
    import sys

    state_root = tmp_path / "state"
    (state_root / "daemon").mkdir(parents=True)
    probe_script = f"""
import fcntl, os
from pathlib import Path
from cruxible_core import storage as storage_mod

root = Path({str(state_root)!r})
r_fd, w_fd = os.pipe()
with storage_mod.instance_membership_lock(root):
    pid = os.fork()
    if pid == 0:
        os.close(r_fd)
        held = getattr(storage_mod._HELD_MEMBERSHIP_FDS, "counts", None)
        locks_n = len(storage_mod._MEMBERSHIP_LOCKS)
        lock_path = root.resolve() / "daemon" / ".instance-membership.lock"
        fd = os.open(lock_path, os.O_RDWR)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                blocked = False
                fcntl.flock(fd, fcntl.LOCK_UN)
            except BlockingIOError:
                blocked = True
        finally:
            os.close(fd)
        os.write(w_fd, f"{{held is None}},{{locks_n}},{{blocked}}".encode())
        os.close(w_fd)
        os._exit(0)
    os.close(w_fd)
    _, status = os.waitpid(pid, 0)
    assert status == 0, status
    data = os.read(r_fd, 128).decode()
    os.close(r_fd)
    assert data == "True,0,True", data
"""
    proc = subprocess.run(
        [sys.executable, "-c", probe_script],
        check=True,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0

    # P2 #5: gc_after_provider_settlement with moved_from_builds + settled_git_oid
    # sweeps the moved-from build even when an intervening acceptance advances head.
    inst = _init(tmp_path / "inst-move-gc")
    operator = _fake_operator(state_root)
    b1, lock1, mat1, dep1 = _distinct_build(tag_char="1", version="1.0.0", provider_id="mover")
    b2, lock2, mat2, dep2 = _distinct_build(tag_char="2", version="2.0.0", provider_id="mover")
    other, _, _, _ = _distinct_build(tag_char="3", version="1.0.0", provider_id="otherp")
    _propose_build(inst, b1, suffix="b1", activate=True)
    _propose_build(inst, b2, suffix="b2", activate=True)
    settled_oid = inst.accepted_coordinate().git_oid
    env1, inst1 = _materialize_fake_custody(
        inst,
        state_root,
        build=b1,
        lock_hex=lock1,
        mat_hex=mat1,
        deployment_digest=dep1,
        install_id="1" * 64,
    )
    _materialize_fake_custody(
        inst,
        state_root,
        build=b2,
        lock_hex=lock2,
        mat_hex=mat2,
        deployment_digest=dep2,
        install_id="2" * 64,
    )
    # Intervening acceptance moves head past settled_oid.
    _propose_build(inst, other, suffix="other", activate=True)
    assert inst.accepted_coordinate().git_oid != settled_oid

    from cruxible_core.runtime import playbill_manager as pm_mod

    fake_mgr = SimpleNamespace(
        get=lambda _id: inst,
        provider_runtime_operator=lambda: operator,
    )
    monkeypatch.setattr(pm_mod, "get_playbill_manager", lambda: fake_mgr)
    report = service.gc_after_provider_settlement(
        "inst-move-gc",
        moved_from_builds=(b1.identity.name,),
        settled_git_oid=settled_oid,
    )
    assert not inst1.exists()
    assert not env1.exists()
    assert inst1 in report.removed_installations
    assert env1 in report.environments.removed_environments


def test_settlement_candidates_from_head_delta_avoids_temporal_pinner_sql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra R6 P1 #2: deriving previously pinned builds when a Line moves parses parent
    blobs in memory with zero temporal provider_pinners SQL queries."""

    inst = _init(tmp_path / "inst-pinner-delta")
    b1, lock1, _, _ = _distinct_build(tag_char="1", version="1.0.0", provider_id="moveable")
    b2, _, _, _ = _distinct_build(tag_char="2", version="2.0.0", provider_id="moveable")
    _propose_build(inst, b1, suffix="b1", activate=True)
    _propose_build(inst, b2, suffix="b2", activate=True)
    _propose_line_pinning_build(inst, b1, line_name="demo.move", suffix="m1", activate=True)

    # Publish a Line successor moving demo.move from b1 -> b2.
    from cruxible_client.contracts.procedures.line_specs import (
        line_spec_digest,
        line_spec_path,
        parse_line_spec,
        render_line_spec,
    )
    from cruxible_client.contracts.provider_operations import LineBinding, binding_pin
    from cruxible_client.contracts.providers import provider_digest

    head = inst.accepted_coordinate()
    tree = fork_tree(inst.immutable_tree_at(head.git_oid))
    lpath = line_spec_path("demo.move")
    prev_line = parse_line_spec(tree[lpath], path=lpath)
    next_line = prev_line.model_copy(
        update={
            "lifecycle": prev_line.lifecycle.model_copy(
                update={"predecessor_digest": line_spec_digest(prev_line).tagged}
            ),
            "bindings": {
                "compute": LineBinding(
                    build=binding_pin(b2.identity, provider_digest(b2).tagged),
                    operation=b2.operations[0].name,
                )
            },
        }
    )
    tree[lpath] = render_line_spec(next_line)
    sub = inst.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="owner"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/line-m2",
            proposed_base_oid=head.git_oid,
        ),
        candidate_tree=tree,
        timestamp=TIMESTAMP,
    )
    assert sub.evaluation.verdict == "candidate", sub.evaluation.diagnostics
    act = service_activate_playbill_proposal(
        inst, proposal_id=sub.admission.proposal_id, activated_by="owner"
    )
    assert act.status == "accepted"

    bound_oids: list[str] = []
    orig_bind = inst.bind_accepted_projection

    def _spy_bind(coord: Any, *args: Any, **kwargs: Any) -> Any:
        bound_oids.append(coord.git_oid)
        return orig_bind(coord, *args, **kwargs)

    monkeypatch.setattr(inst, "bind_accepted_projection", _spy_bind)
    locks, builds = service._settlement_candidates_from_head_delta(inst)  # noqa: SLF001
    assert b1.identity.name in builds
    assert f"sha256:{lock1}" in locks
    # Zero temporal projection binds on the parent generation for Line-only delta!
    assert bound_oids == []


def test_deferred_provider_move_activation_and_route_settled_oid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra R8 P1 #2 & P2 #4:
    1) A deferred provider move proposal activated later via service_activate_playbill_proposal
       automatically sweeps the superseded environment and installation custody.
    2) Standalone provider_move and provider_retire return and pass the post-acceptance
       accepted_coordinate git_oid (not the pre-change base OID) to GC."""

    import threading

    from cruxible_client.contracts.provider_installation import ProviderMoveRequest
    from cruxible_core.runtime import playbill_manager as pm_mod
    from cruxible_core.server.routes import playbill as routes_mod
    from cruxible_core.service.procedures.provider_builds import (
        service_move_provider,
    )

    state_root = tmp_path / "state"
    (state_root / "daemon").mkdir(parents=True)
    inst = _init(state_root / "instances" / "inst_deferred")
    operator = _fake_operator(state_root)
    fake_mgr = SimpleNamespace(
        _lock=threading.RLock(),
        _instances={inst.descriptor.instance_id: inst},
        get=lambda _id: inst,
        provider_runtime_operator=lambda: operator,
    )
    monkeypatch.setattr(pm_mod, "get_playbill_manager", lambda: fake_mgr)

    b1, lock1, mat1, dep1 = _distinct_build(tag_char="1", version="1.0.0", provider_id="deferred")
    b2, lock2, mat2, dep2 = _distinct_build(tag_char="2", version="2.0.0", provider_id="deferred")
    _propose_build(inst, b1, suffix="b1", activate=True)
    _propose_build(inst, b2, suffix="b2", activate=True)
    _propose_line_pinning_build(inst, b1, line_name="demo.def", suffix="l1", activate=True)

    env1, inst1 = _materialize_fake_custody(
        inst,
        state_root,
        build=b1,
        lock_hex=lock1,
        mat_hex=mat1,
        deployment_digest=dep1,
        install_id="1" * 64,
    )
    env2, inst2 = _materialize_fake_custody(
        inst,
        state_root,
        build=b2,
        lock_hex=lock2,
        mat_hex=mat2,
        deployment_digest=dep2,
        install_id="2" * 64,
    )

    # 1. Propose move (may_activate=False) -> custody must stay until activation.
    proposed = service_move_provider(
        inst,
        ProviderMoveRequest(provider="deferred", to=b2.identity.name, dry_run=False),
        actor_id="owner",
        timestamp=TIMESTAMP,
        may_activate=False,
    )
    assert proposed.status == "proposed" and proposed.proposal_id is not None
    assert env1.is_dir() and inst1.is_dir()

    # Activating the deferred proposal through the common proposal service sweeps b1!
    act = service_activate_playbill_proposal(
        inst, proposal_id=proposed.proposal_id, activated_by="owner"
    )
    assert getattr(act, "status", None) == "accepted"
    assert not env1.exists(), "deferred proposal activation must sweep superseded env"
    assert not inst1.exists(), "deferred proposal activation must sweep superseded installation"
    assert env2.is_dir() and inst2.is_dir()

    # 2. Route-level check for provider_move and provider_retire (Astra R8 P2 #4 + R9 P2 #2):
    #    verify result.coordinate equals the post-acceptance OID AND custody GC runs
    #    EXACTLY ONCE per accepted standalone move/retire (single ownership in _activate_candidate).
    b3, _, _, _ = _distinct_build(tag_char="3", version="3.0.0", provider_id="deferred")
    _propose_build(inst, b3, suffix="b3", activate=True)
    delta_oids: list[str] = []
    custody_calls: list[dict[str, Any]] = []
    orig_delta_gc = service.gc_after_accepted_provider_delta
    orig_custody_gc = service.service_gc_provider_custody

    def _spy_delta_gc(instance: Any, *, settled_git_oid: str) -> Any:
        delta_oids.append(settled_git_oid)
        return orig_delta_gc(instance, settled_git_oid=settled_git_oid)

    def _spy_custody_gc(instance: Any, **kwargs: Any) -> Any:
        custody_calls.append(dict(kwargs))
        return orig_custody_gc(instance, **kwargs)

    monkeypatch.setattr(service, "gc_after_accepted_provider_delta", _spy_delta_gc)
    monkeypatch.setattr(service, "service_gc_provider_custody", _spy_custody_gc)
    monkeypatch.setattr(routes_mod, "resolve_server_instance_id", lambda iid: iid)

    pre_move_oid = inst.accepted_coordinate().git_oid
    monkeypatch.setattr(
        routes_mod.playbill_api,
        "playbill_provider_move",
        lambda _iid, req: service_move_provider(inst, req, actor_id="owner", timestamp=TIMESTAMP),
    )
    move_res = routes_mod.provider_move(
        inst.descriptor.instance_id,
        ProviderMoveRequest(provider="deferred", to=b3.identity.name, dry_run=False),
    )
    post_move_oid = inst.accepted_coordinate().git_oid
    assert move_res.status == "accepted"
    assert post_move_oid != pre_move_oid
    assert move_res.coordinate is not None and move_res.coordinate.git_oid == post_move_oid
    assert delta_oids == [post_move_oid], "standalone provider_move must run delta GC exactly once"
    assert len(custody_calls) == 1, "standalone provider_move must invoke custody GC exactly once"

    delta_oids.clear()
    custody_calls.clear()
    pre_retire_oid = inst.accepted_coordinate().git_oid
    monkeypatch.setattr(
        routes_mod.playbill_api,
        "playbill_provider_retire",
        lambda _iid, req: service_retire_provider(inst, req, actor_id="owner", timestamp=TIMESTAMP),
    )
    retire_res = routes_mod.provider_retire(
        inst.descriptor.instance_id,
        ProviderRetireRequest(build=b1.identity.name, dry_run=False),
    )
    post_retire_oid = inst.accepted_coordinate().git_oid
    assert retire_res.status == "retired"
    assert post_retire_oid != pre_retire_oid
    assert retire_res.coordinate is not None and retire_res.coordinate.git_oid == post_retire_oid
    assert delta_oids == [post_retire_oid], "standalone provider_retire must run delta GC once"
    assert len(custody_calls) == 1, "standalone provider_retire must invoke custody GC once"


def test_post_accept_gc_error_preserves_acceptance_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra R9 P1 #1: an unreadable provider custody directory during post-accept GC must
    never hide a committed acceptance receipt or bypass workspace advertisement/mirroring,
    and the queued settlement OID must clean up once permissions recover."""

    import threading

    from cruxible_client.contracts.provider_installation import ProviderMoveRequest
    from cruxible_core.runtime import playbill_manager as pm_mod
    from cruxible_core.service.procedures.provider_builds import service_move_provider

    state_root = tmp_path / "state"
    (state_root / "daemon").mkdir(parents=True)
    inst = _init(state_root / "instances" / "inst_gc_err")
    operator = _fake_operator(state_root)
    fake_mgr = SimpleNamespace(
        _lock=threading.RLock(),
        _instances={inst.descriptor.instance_id: inst},
        get=lambda _id: inst,
        provider_runtime_operator=lambda: operator,
    )
    monkeypatch.setattr(pm_mod, "get_playbill_manager", lambda: fake_mgr)

    b1, lock1, mat1, dep1 = _distinct_build(tag_char="1", version="1.0.0", provider_id="gcerr")
    b2, lock2, mat2, dep2 = _distinct_build(tag_char="2", version="2.0.0", provider_id="gcerr")
    _propose_build(inst, b1, suffix="b1", activate=True)
    _propose_build(inst, b2, suffix="b2", activate=True)
    _propose_line_pinning_build(inst, b1, line_name="demo.gcerr", suffix="l1", activate=True)

    env1, inst1 = _materialize_fake_custody(
        inst,
        state_root,
        build=b1,
        lock_hex=lock1,
        mat_hex=mat1,
        deployment_digest=dep1,
        install_id="a" * 64,
    )
    env2, inst2 = _materialize_fake_custody(
        inst,
        state_root,
        build=b2,
        lock_hex=lock2,
        mat_hex=mat2,
        deployment_digest=dep2,
        install_id="b" * 64,
    )
    proposed = service_move_provider(
        inst,
        ProviderMoveRequest(provider="gcerr", to=b2.identity.name, dry_run=False),
        actor_id="owner",
        timestamp=TIMESTAMP,
        may_activate=False,
    )
    assert proposed.status == "proposed" and proposed.proposal_id is not None

    advertise_calls = 0
    mirror_calls = 0
    orig_adv = inst.advertise_workspace
    orig_mirror = inst.request_ledger_mirror

    def _spy_adv() -> Any:
        nonlocal advertise_calls
        advertise_calls += 1
        return orig_adv()

    def _spy_mirror() -> Any:
        nonlocal mirror_calls
        mirror_calls += 1
        return orig_mirror()

    monkeypatch.setattr(inst, "advertise_workspace", _spy_adv)
    monkeypatch.setattr(inst, "request_ledger_mirror", _spy_mirror)

    # Make custody directory unreadable so GC raises PermissionError.
    envs_root = state_root / "provider-environments"
    envs_root.chmod(0o000)
    try:
        receipt = service_activate_playbill_proposal(
            inst, proposal_id=proposed.proposal_id, activated_by="owner"
        )
    finally:
        envs_root.chmod(0o700)

    assert receipt.status == "accepted"
    assert receipt.accepted_coordinate is not None
    settled_oid = receipt.accepted_coordinate.git_oid
    assert inst.accepted_coordinate().git_oid == settled_oid
    assert advertise_calls == 1, "workspace advertisement must still run when GC fails"
    assert mirror_calls == 1, "ledger mirror request must still run when GC fails"
    # Superseded shared env survived while unreadable.
    assert env1.is_dir()

    # Retrying after permissions recover sweeps superseded custody cleanly.
    retry_report = service.gc_after_accepted_provider_delta(inst, settled_git_oid=settled_oid)
    assert retry_report is not None and retry_report.skipped_reason is None
    assert not env1.exists(), "retry must sweep superseded env"
    assert not inst1.exists(), "retry must sweep superseded installation"
    assert env2.is_dir() and inst2.is_dir()


def test_delayed_settlement_gc_and_retired_reinstall_after_mvcc_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra R9 P1 #2 & P2 #1 (trimmed design):
    1) After MVCC eviction, delayed settlement GC skips evicted historical projections in O(1)
       with zero rebuilds/history walks (deferring rare leftovers to startup/explicit GC).
    2) Retiring a provider's final live build, running unrelated acceptances + MVCC eviction,
       and installing a successor still finds the retired build via live
       ``provider_heads.last_retired_paths_json`` with zero rebuilds."""

    from cruxible_client.contracts.providers import provider_path
    from cruxible_core.compiler.assembler import ProjectionAssembler
    from cruxible_core.runtime.retention import RetentionSettings

    state_root = tmp_path / "state"
    (state_root / "daemon").mkdir(parents=True)
    inst = _init(state_root / "instances" / "inst_evict")
    # Keep 2 retained generations (head + immediate parent) so earlier generations evict.
    inst.retention = RetentionSettings(generations=2)

    b1, _lock1, _mat1, _dep1 = _distinct_build(tag_char="1", version="1.0.0", provider_id="evictp")
    b2, lock2, _mat2, _dep2 = _distinct_build(tag_char="2", version="2.0.0", provider_id="evictp")
    b3, _lock3, _mat3, _dep3 = _distinct_build(tag_char="3", version="3.0.0", provider_id="evictp")

    _propose_build(inst, b1, suffix="b1", activate=True)
    _propose_build(inst, b2, suffix="b2", activate=True)
    oid_b2 = inst.accepted_coordinate().git_oid

    # Retire both builds so evictp has zero live builds (b2 was the last live head).
    ret1 = service_retire_provider(
        inst,
        ProviderRetireRequest(build=b1.identity.name, dry_run=False),
        actor_id="owner",
        timestamp=TIMESTAMP,
    )
    assert ret1.status == "retired"
    ret2 = service_retire_provider(
        inst,
        ProviderRetireRequest(build=b2.identity.name, dry_run=False),
        actor_id="owner",
        timestamp=TIMESTAMP,
    )
    assert ret2.status == "retired"

    # Run 4 unrelated provider acceptances under retention=2 to force MVCC compaction/eviction
    # of oid_b2 and the retirement generation.
    for idx in range(4):
        other_b, _, _, _ = _distinct_build(
            tag_char=str(idx + 4), version=f"1.{idx}.0", provider_id=f"unrelated{idx}"
        )
        _propose_build(inst, other_b, suffix=f"unrel{idx}", activate=True)

    # P2 #1: live provider_heads.last_retired_paths_json survived eviction!
    head_after_eviction = inst.accepted_coordinate().git_oid
    assert service._last_retired_head_provider_paths(inst, head_after_eviction, "evictp") == {
        provider_path(b2.identity.name)
    }

    # Spy on historical projection rebuilds and coordinate-history walks.
    assemble_calls = 0
    coord_walks = 0
    orig_assemble = ProjectionAssembler.assemble
    orig_walk = inst._accepted_coordinates_by_sequence

    def _spy_assemble(self: Any, request: Any) -> Any:
        nonlocal assemble_calls
        assemble_calls += 1
        return orig_assemble(self, request)

    def _spy_walk() -> Any:
        nonlocal coord_walks
        coord_walks += 1
        return orig_walk()

    monkeypatch.setattr(ProjectionAssembler, "assemble", _spy_assemble)
    monkeypatch.setattr(inst, "_accepted_coordinates_by_sequence", _spy_walk)

    # P1 #2: delayed settlement GC on the already-evicted oid_b2 returns cleanly in O(1)
    # with ZERO historical projection rebuilds and ZERO coordinate-history walks!
    delayed_locks, delayed_builds = service._settlement_candidates_from_head_delta(
        inst, settled_git_oid=oid_b2
    )
    assert delayed_locks == () and delayed_builds == ()
    assert assemble_calls == 0, "delayed settlement GC must not rebuild evicted projections"
    assert coord_walks == 0, "delayed settlement GC must not walk accepted coordinate history"

    # P2 #1 end-to-end: installing successor b3 after retirement + eviction finds b2
    # from retained parent's last_retired_paths_json with zero rebuilds!
    _propose_build(inst, b3, suffix="b3", activate=True)
    oid_b3 = inst.accepted_coordinate().git_oid
    assemble_calls = 0
    coord_walks = 0
    reinstall_locks, reinstall_builds = service._affected_retired_provider_keys(
        inst, provider_name="evictp", settled_git_oid=oid_b3
    )
    assert f"sha256:{lock2}" in reinstall_locks or lock2 in reinstall_locks
    assert b2.identity.name in reinstall_builds
    assert assemble_calls == 0
    assert coord_walks == 0


def test_wanted_identities_pinner_check_o1_vm_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra R9 P1 #3: checking whether one candidate build is pinned by any Line via
    ``_collect_instance_provider_refs`` runs in O(1) SQLite VM steps via EXISTS instead
    of scanning every pinner row."""

    import sqlite3
    from contextlib import contextmanager

    from cruxible_core.indexes.provider_heads import SCHEMA_SQL as HEADS_SCHEMA

    build, lock_hex, _mat_hex, _dep = _distinct_build(
        tag_char="9", version="1.0.0", provider_id="pintest"
    )
    build_id = build.identity.qualified
    build_path = provider_path(build.identity.name)
    build_bytes = render_provider(build)

    from cruxible_core.service.proposals import proposals as proposals_mod

    @contextmanager
    def _empty_inventory(*_args: Any, **_kwargs: Any) -> Any:
        yield None

    monkeypatch.setattr(proposals_mod, "_bound_inventory", _empty_inventory)

    def _measure(n_pinners: int) -> tuple[int, Any]:
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            """
            CREATE TABLE providers (
              identity TEXT PRIMARY KEY,
              path TEXT NOT NULL,
              lifecycle TEXT NOT NULL,
              control_domain TEXT NOT NULL,
              provider_name TEXT NOT NULL,
              build_key TEXT,
              provider_version TEXT,
              lock_sha256 TEXT,
              registration_sequence INTEGER NOT NULL
            ) STRICT;
            """
            + HEADS_SCHEMA
        )
        conn.execute(
            "INSERT INTO providers VALUES (?,?,?,?,?,?,?,?,?)",
            (
                build_id,
                build_path,
                "live",
                "local",
                "pintest",
                None,
                "1.0.0",
                f"sha256:{lock_hex}",
                1,
            ),
        )
        conn.execute(
            "INSERT INTO provider_heads VALUES ('pintest', NULL, 0, '[]', '[]')",
        )
        conn.execute("INSERT INTO provider_control_domains VALUES ('pintest', 'local', 1)")
        conn.executemany(
            "INSERT INTO provider_pinners VALUES (?,?,?,?)",
            [
                (f"Line:pin.{i:04d}", build_id, "sha256:" + "d" * 64, "pintest")
                for i in range(n_pinners)
            ],
        )

        class _FakeTyped:
            def __init__(self) -> None:
                self.connection = conn

            def member_bytes(self, _path: str) -> bytes:
                return build_bytes

        class _FakeInstance:
            root = tmp_path

            def accepted_coordinate(self) -> Any:
                return SimpleNamespace(
                    git_oid="a" * 40,
                    semantic_root="sha256:" + "1" * 64,
                    generation_root="sha256:" + "2" * 64,
                    compiler=SimpleNamespace(rule_digest="sha256:" + "3" * 64),
                )

            @contextmanager
            def bind_accepted_projection(self, _coord: Any) -> Any:
                yield SimpleNamespace(typed=_FakeTyped())

            def proposal_evidence(self) -> Any:
                return SimpleNamespace()

        steps = 0

        def _tick() -> int:
            nonlocal steps
            steps += 1
            return 0

        conn.set_progress_handler(_tick, 1)
        try:
            refs = service._collect_instance_provider_refs(  # noqa: SLF001
                _FakeInstance(),  # type: ignore[arg-type]
                candidate_build_names=(build.identity.name,),
            )
        finally:
            conn.set_progress_handler(None, 0)
            conn.close()
        return steps, refs

    steps_small, refs_small = _measure(10)
    steps_large, refs_large = _measure(1000)
    assert refs_small is not None and build.identity.name in refs_small.build_names
    assert (lock_hex, f"sha256-{_mat_hex}") in refs_small.env_keys
    assert refs_large is not None and build.identity.name in refs_large.build_names
    assert (lock_hex, f"sha256-{_mat_hex}") in refs_large.env_keys
    assert steps_large <= steps_small + 10, (
        f"pinner EXISTS probe scaled with pinners: 10->{steps_small} vs 1000->{steps_large}"
    )


def test_macos_relocatable_python_uses_per_environment_interpreter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.providers import package_materialization as materialization

    monkeypatch.setattr(materialization.sys, "platform", "darwin")
    for prefix, expected in (("/install", None), ("/opt/python", tmp_path / "runtimes")):
        args = f"'--host=aarch64-apple-darwin' '--prefix={prefix}'"
        monkeypatch.setattr(
            materialization.sysconfig, "get_config_var", lambda key, value=args: value
        )
        assert materialization._shared_runtime_dir(tmp_path) == expected
    monkeypatch.setattr(materialization.sys, "platform", "linux")
    assert materialization._shared_runtime_dir(tmp_path) is None
