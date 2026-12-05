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
