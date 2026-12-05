"""Regression tests closing every Round 1 Codex review finding (H1-H4, M1-M5)."""

from __future__ import annotations

import json
import os
import stat
import threading
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from cruxible_client.contracts.authoring.inputs import LineInput
from cruxible_client.contracts.procedures.authored import InvokeStep, ProjectStep
from cruxible_client.contracts.procedures.line_specs import parse_line_spec
from cruxible_client.contracts.provider_execution import (
    ProviderSecretReference,
)
from cruxible_client.contracts.provider_operations import LineSecretRef
from cruxible_core.cli.main import cli
from cruxible_core.providers.build_moves import _rebound_line, build_move
from cruxible_core.providers.observation_carry import build_move_refusal
from cruxible_core.providers.provider_local_runtime import (
    EnvironmentProviderSecretResolver,
    FileProviderSecretStore,
    ProviderSecretResolverRegistry,
    _open_secret_channel,
    provider_environment_secret_key,
)
from cruxible_core.providers.provider_process_leases import ProviderLocalRuntimeRefused
from cruxible_core.providers.provider_runtime_contract import MAX_PROVIDER_SECRET_BUNDLE_BYTES
from cruxible_core.service.procedures.procedure_runs import (
    ProcedureRunRequest,
    service_run_playbill_procedure,
)
from tests.support.operation_world import (
    LINE,
    NOW,
    PROCEDURE,
    Invoker,
    Operator,
    actor,
    author_line,
    author_procedure,
    operation,
    operation_build,
    slotted_spec,
    world,
)
from tests.support.procedures import procedure_limits, procedure_spec, ref

pytestmark = pytest.mark.executor_only


class _Clock:
    def __init__(self, at: Any) -> None:
        self.at = at

    def now(self) -> Any:
        return self.at

    def monotonic_ns(self) -> int:
        return time.monotonic_ns()


def test_h1_nested_direct_run_with_no_parent_provider_nodes_isolates_child_secrets(
    tmp_path: Path,
) -> None:
    """Changing a child's secret binding must yield a distinct parent run_id and re-invoke."""

    secret_op = operation(
        "compute",
        effect="external_read",
        secrets=({"name": "token", "description": "Bearer token.", "required": True},),
    )
    build = operation_build(operations=(secret_op,))
    instance = world(tmp_path, build)
    author_procedure(instance, slotted_spec(name="child.proc", effect="external_read"))

    parent_spec = procedure_spec(
        procedure="parent.proc",
        params={"value": "int"},
        output={"value": "int"},
        steps=[
            InvokeStep(
                invoke="child.proc",
                input={},
                params={"value": ref("$params.value")},
                **{"as": "child"},
            ),
            ProjectStep(
                project="out",
                fields={"value": ref("$steps.child.value.value")},
            ),
        ],
        returns="out",
        hard_caps=procedure_limits(provider_calls=2),
    )
    author_procedure(instance, parent_spec, name="parent-proc")

    store = FileProviderSecretStore(tmp_path / "custody")
    store.store_next("demo", "a", "secret-val-a")
    store.store_next("demo", "b", "secret-val-b")
    registry = ProviderSecretResolverRegistry((store,))

    seen_refs: list[tuple[tuple[str, str], ...]] = []

    class _TrackingInvoker(Invoker):
        def invoke_provider(  # type: ignore[no-untyped-def]
            self, *, occurrence, context, invocation_id, bound, deadline
        ):
            seen_refs.append(tuple((r.ref, r.epoch) for r in occurrence.secret_plan.references))
            return super().invoke_provider(
                occurrence=occurrence,
                context=context,
                invocation_id=invocation_id,
                bound=bound,
                deadline=deadline,
            )

    operator = Operator(_TrackingInvoker(), secret_resolvers=registry)
    run_a = service_run_playbill_procedure(
        instance,
        name="parent.proc",
        request=ProcedureRunRequest.model_validate(
            {
                "input": {},
                "parameters": {"value": 10},
                "evaluation_time": NOW.isoformat(),
                "secrets": {"child.compute": {"token": "demo/a"}},
            }
        ),
        actor_context=actor(),
        caller_rung=2,
        daemon_clock=_Clock(NOW),
        provider_runtime_operator=operator,  # type: ignore[arg-type]
    )
    run_b = service_run_playbill_procedure(
        instance,
        name="parent.proc",
        request=ProcedureRunRequest.model_validate(
            {
                "input": {},
                "parameters": {"value": 10},
                "evaluation_time": NOW.isoformat(),
                "secrets": {"child.compute": {"token": "demo/b"}},
            }
        ),
        actor_context=actor(),
        caller_rung=2,
        daemon_clock=_Clock(NOW),
        provider_runtime_operator=operator,  # type: ignore[arg-type]
    )
    assert run_a.status == "succeeded", run_a
    assert run_b.status == "succeeded", run_b
    assert run_a.run_id != run_b.run_id
    assert seen_refs == [(("demo/a", "1"),), (("demo/b", "1"),)]

    # Rotating demo/a from epoch 1 -> 2 at identical coordinate/evaluation_time/input
    # MUST yield a distinct parent run_id and re-invoke the child with epoch 2.
    rotated = store.store_next("demo", "a", "secret-val-a-v2")
    assert rotated.epoch == "2"
    run_a_v2 = service_run_playbill_procedure(
        instance,
        name="parent.proc",
        request=ProcedureRunRequest.model_validate(
            {
                "input": {},
                "parameters": {"value": 10},
                "evaluation_time": NOW.isoformat(),
                "secrets": {"child.compute": {"token": "demo/a"}},
            }
        ),
        actor_context=actor(),
        caller_rung=2,
        daemon_clock=_Clock(NOW),
        provider_runtime_operator=operator,  # type: ignore[arg-type]
    )
    assert run_a_v2.status == "succeeded", run_a_v2
    assert run_a_v2.run_id != run_a.run_id
    assert run_a_v2.run_id != run_b.run_id
    assert seen_refs == [(("demo/a", "1"),), (("demo/b", "1"),), (("demo/a", "2"),)]


def test_h2_epoch_immutability_remove_recreate_monotonicity_and_concurrency(
    tmp_path: Path,
) -> None:
    store = FileProviderSecretStore(tmp_path / "secrets")
    ref1 = store.store_next("demo", "key", "material-v1")
    assert ref1.epoch == "1"

    # Overwriting existing epoch 1 must refuse and leave material untouched.
    with pytest.raises(ProviderLocalRuntimeRefused) as dup:
        store.store_next("demo", "key", "material-replaced", epoch="1")
    assert dup.value.code == "secret_reference_invalid"
    assert store.resolve(ref1) == "material-v1"

    # CLI overwrite with --epoch 1 also refuses.
    runner = CliRunner()
    state_root = tmp_path / "cli-state"
    c1 = runner.invoke(
        cli,
        ["secret", "set", "demo/key", "--from-stdin", "--state-root", str(state_root), "--json"],
        input="tok-1\n",
    )
    assert c1.exit_code == 0, c1.output
    assert json.loads(c1.output)["epoch"] == "1"

    c1_dup = runner.invoke(
        cli,
        [
            "secret",
            "set",
            "demo/key",
            "--epoch",
            "1",
            "--from-stdin",
            "--state-root",
            str(state_root),
        ],
        input="tok-evil\n",
    )
    assert c1_dup.exit_code != 0

    # Remove and recreate automatically allocates epoch 2 (never reuses 1).
    rm = runner.invoke(cli, ["secret", "remove", "demo/key", "--state-root", str(state_root)])
    assert rm.exit_code == 0, rm.output

    c_reuse = runner.invoke(
        cli,
        [
            "secret",
            "set",
            "demo/key",
            "--epoch",
            "1",
            "--from-stdin",
            "--state-root",
            str(state_root),
        ],
        input="tok-reused\n",
    )
    assert c_reuse.exit_code != 0

    c2 = runner.invoke(
        cli,
        ["secret", "set", "demo/key", "--from-stdin", "--state-root", str(state_root), "--json"],
        input="tok-2\n",
    )
    assert c2.exit_code == 0, c2.output
    assert json.loads(c2.output)["epoch"] == "2"

    # Concurrent automatic setters allocate distinct epochs without clobbering.
    allocated: list[str] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(4)

    def worker(idx: int) -> None:
        try:
            barrier.wait()
            r = store.store_next("demo", "race", f"val-{idx}")
            allocated.append(r.epoch)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert sorted(allocated, key=int) == ["1", "2", "3", "4"]

    # Malformed metadata ({}, wrongly typed used_epochs, non-monotonic next_seq) must fail closed
    # and never silently re-allocate epoch 1 after deletion.
    store.delete("demo", "key")
    meta_file = store.root / ".meta" / store._meta_filename("demo", "key")
    for bad_payload in (
        "{}",
        json.dumps(
            {
                "version": 1,
                "realm": "demo",
                "name": "key",
                "active": None,
                "next_seq": 2,
                "live_epochs": [],
                "used_epochs": "1",
            }
        ),
        json.dumps(
            {
                "version": 1,
                "realm": "demo",
                "name": "key",
                "active": None,
                "next_seq": 1,
                "live_epochs": [],
                "used_epochs": ["1"],
            }
        ),
    ):
        meta_file.write_text(bad_payload, encoding="utf-8")
        with pytest.raises(ProviderLocalRuntimeRefused) as bad_meta:
            store.store_next("demo", "key", "should-fail")
        assert bad_meta.value.code == "secret_reference_invalid"


def test_h3_and_h4_ancestor_symlinks_permissions_under_umask_022_and_dot_epochs(
    tmp_path: Path,
) -> None:
    # Under umask 022, every custody directory (root, items, item dir, .meta, .tmp) must be 0700.
    old_umask = os.umask(0o022)
    try:
        store = FileProviderSecretStore(tmp_path / "custody")
        ref = store.store_next("demo", "key", "secret-val")
        mat = store.material_path(ref)
        assert stat.S_IMODE(store.root.stat().st_mode) == 0o700
        assert stat.S_IMODE((store.root / "items").stat().st_mode) == 0o700
        assert stat.S_IMODE(mat.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE((store.root / ".meta").stat().st_mode) == 0o700
        assert stat.S_IMODE((store.root / ".tmp").stat().st_mode) == 0o700
        assert stat.S_IMODE(mat.stat().st_mode) == 0o600
    finally:
        os.umask(old_umask)

    # Ancestor symlink at <state-root>/daemon refuses CLI secret set and anchored store init.
    outside = tmp_path / "outside"
    outside.mkdir()
    sym_state = tmp_path / "sym-state"
    sym_state.mkdir()
    (sym_state / "daemon").symlink_to(outside)
    with pytest.raises(ProviderLocalRuntimeRefused) as anc_exc:
        FileProviderSecretStore(sym_state / "daemon" / "provider-secrets", anchor=sym_state)
    assert anc_exc.value.code == "secret_reference_invalid"

    runner = CliRunner()
    sym_cli = runner.invoke(
        cli,
        [
            "secret",
            "set",
            "demo/key",
            "--from-stdin",
            "--state-root",
            str(sym_state),
        ],
        input="blocked\n",
    )
    assert sym_cli.exit_code != 0
    assert list(outside.iterdir()) == []

    # Symlink inside items/<digest> refuses write, read, exists, and delete.
    sym_ref = ProviderSecretReference(realm="symrealm", name="key", epoch="1", resolver_kind="file")
    sym_item_dir = store.material_path(sym_ref).parent
    sym_item_dir.symlink_to(outside)
    with pytest.raises(ProviderLocalRuntimeRefused) as w_exc:
        store.put(sym_ref, "nope")
    assert w_exc.value.code == "secret_reference_invalid"

    # Leaf symlink replacing a committed epoch file refuses resolve and exists.
    committed = store.store_next("demo", "leafsym", "real-val")
    leaf_path = store.material_path(committed)
    leaf_path.unlink()
    (outside / "stolen").write_text("exfil", encoding="utf-8")
    leaf_path.symlink_to(outside / "stolen")
    with pytest.raises(ProviderLocalRuntimeRefused) as r_exc:
        store.resolve(committed)
    assert r_exc.value.code == "secret_reference_invalid"
    with pytest.raises(ProviderLocalRuntimeRefused) as e_exc:
        store.exists(committed)
    assert e_exc.value.code == "secret_reference_invalid"
    with pytest.raises(ProviderLocalRuntimeRefused) as d_exc:
        store.delete("demo", "leafsym")
    assert d_exc.value.code == "secret_reference_invalid"

    # H4: dot-prefixed epoch refuses at store and CLI, never escaping list or remove.
    with pytest.raises(ProviderLocalRuntimeRefused) as dot_exc:
        store.store_next("demo", "key", "hidden", epoch=".secret-fixture")
    assert dot_exc.value.code == "secret_reference_invalid"

    dot_cli = runner.invoke(
        cli,
        [
            "secret",
            "set",
            "demo/key",
            "--epoch",
            ".secret-fixture",
            "--from-stdin",
            "--state-root",
            str(tmp_path / "cli"),
        ],
        input="hidden\n",
    )
    assert dot_cli.exit_code != 0


def test_m1_environment_admission_reads_zero_material_and_scales_o1_with_unrelated_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ref = ProviderSecretReference(
        realm="legal", name="env-m1", epoch="5", resolver_kind="environment"
    )
    key = provider_environment_secret_key(ref)
    monkeypatch.setenv(key, "top-secret-env-value")

    # Instrument os.environ.__getitem__ and confirm ZERO reads during build_plan.
    getitem_calls: list[str] = []
    orig_getitem = type(os.environ).__getitem__

    def traced_getitem(self: Any, item: str) -> str:
        getitem_calls.append(item)
        return orig_getitem(self, item)

    monkeypatch.setattr(type(os.environ), "__getitem__", traced_getitem)
    resolver = EnvironmentProviderSecretResolver()
    registry = ProviderSecretResolverRegistry((resolver,))
    plan = registry.build_plan(
        {"api_token": LineSecretRef(realm="legal", name="env-m1", resolver_kind="environment")}
    )
    assert getitem_calls == [], f"Admission read env secret material: {getitem_calls}"
    assert plan.references[0].epoch == "5"

    # Counting mapping: build_plan visits ZERO unrelated keys regardless of N (10 vs 1,000).
    class _CountingMapping(Mapping[str, str]):
        def __init__(self, data: dict[str, str]) -> None:
            self._data = data
            self.iter_visits = 0
            self.getitem_calls = 0

        def __getitem__(self, k: str) -> str:
            self.getitem_calls += 1
            return self._data[k]

        def __iter__(self) -> Iterator[str]:
            for k in self._data:
                self.iter_visits += 1
                yield k

        def __len__(self) -> int:
            return len(self._data)

    counts = []
    for n_unrelated in (10, 1000):
        mapping = _CountingMapping(
            {**{f"UNRELATED_{i}": "x" for i in range(n_unrelated)}, key: "secret-val"}
        )
        env_res = EnvironmentProviderSecretResolver(mapping)
        mapping.iter_visits = 0
        mapping.getitem_calls = 0
        reg = ProviderSecretResolverRegistry((env_res,))
        reg.build_plan(
            {"api_token": LineSecretRef(realm="legal", name="env-m1", resolver_kind="environment")}
        )
        counts.append((mapping.iter_visits, mapping.getitem_calls))
    assert counts == [(0, 0), (0, 0)]

    # Mutating os.environ (same-length or length-changing) never causes admission scans
    # or exists/active_epoch disagreement; explicit refresh() picks up rotations cleanly.
    ref6 = ProviderSecretReference(
        realm="legal", name="env-m1", epoch="6", resolver_kind="environment"
    )
    key6 = provider_environment_secret_key(ref6)
    monkeypatch.setenv("UNRELATED_TO_DROP", "x")
    env_res_live = EnvironmentProviderSecretResolver()
    reg_live = ProviderSecretResolverRegistry((env_res_live,))
    monkeypatch.delenv("UNRELATED_TO_DROP")
    monkeypatch.setenv(key6, "top-secret-env-value-v6")
    # Clear monkeypatch's own os.environ lookups before checking admission/refresh.
    getitem_calls.clear()
    # Consistent before refresh: neither exists(6) nor active_epoch sees unrefreshed key.
    assert env_res_live.exists(ref6) is False
    assert (
        reg_live.build_plan(
            {"api_token": LineSecretRef(realm="legal", name="env-m1", resolver_kind="environment")}
        )
        .references[0]
        .epoch
        == "5"
    )
    env_res_live.refresh()
    assert env_res_live.exists(ref6) is True
    assert (
        reg_live.build_plan(
            {"api_token": LineSecretRef(realm="legal", name="env-m1", resolver_kind="environment")}
        )
        .references[0]
        .epoch
        == "6"
    )
    assert getitem_calls == []


def test_m2_narrowing_secret_slots_on_build_move_retains_observation_settle(
    tmp_path: Path,
) -> None:
    op_ab = operation(
        "compute",
        effect="external_read",
        secrets=(
            {"name": "a", "description": "Secret A.", "required": True},
            {"name": "b", "description": "Secret B.", "required": True},
        ),
    )
    op_a = operation(
        "compute",
        effect="external_read",
        secrets=({"name": "a", "description": "Secret A.", "required": True},),
    )
    op_none = operation("compute", effect="external_read")
    op_ac = operation(
        "compute",
        effect="external_read",
        secrets=(
            {"name": "a", "description": "Secret A.", "required": True},
            {"name": "c", "description": "Secret C.", "required": False},
        ),
    )

    build_ab = operation_build(build="a", operations=(op_ab,))
    build_a = operation_build(build="b", operations=(op_a,))
    build_none = operation_build(build="c", operations=(op_none,))
    build_ac = operation_build(build="d", operations=(op_ac,))

    instance = world(tmp_path, build_ab, build_a, build_none, build_ac)
    author_procedure(instance, slotted_spec(effect="external_read"))
    author_line(
        instance,
        bindings={"compute": build_ab.identity.name},
        secrets={"compute": {"a": "demo/a", "b": "demo/b"}},
    )
    before = instance.tree_at(instance.accepted_coordinate().git_oid)
    line_path = f"lines/{LINE}.json"
    old_line = parse_line_spec(before[line_path], path=line_path)
    assert old_line.artifact_format == "cruxible-line-v9"

    # Narrowing {a, b} -> {a} keeps settle (None refusal).
    move_a = build_move(before, build_ab.identity.name, build_a.identity.name)
    rebound_a = _rebound_line(before, {}, line_path, {build_ab.identity.qualified: move_a})
    assert rebound_a is not None
    new_line_a = parse_line_spec(rebound_a, path=line_path)
    assert list(new_line_a.bindings["compute"].secrets) == ["a"]
    assert build_move_refusal(old_line, new_line_a, before=before, after=before) is None

    # Narrowing {a, b} -> {} transitions v9 -> v8 and STILL keeps settle (None refusal).
    move_none = build_move(before, build_ab.identity.name, build_none.identity.name)
    rebound_none = _rebound_line(before, {}, line_path, {build_ab.identity.qualified: move_none})
    assert rebound_none is not None
    new_line_none = parse_line_spec(rebound_none, path=line_path)
    assert new_line_none.artifact_format == "cruxible-line-v8"
    assert build_move_refusal(old_line, new_line_none, before=before, after=before) is None

    # Adding a new secret slot c (even optional) demotes with secrets_widened.
    move_ac = build_move(before, build_ab.identity.name, build_ac.identity.name)
    rebound_ac = _rebound_line(before, {}, line_path, {build_ab.identity.qualified: move_ac})
    assert rebound_ac is not None
    new_line_ac = parse_line_spec(rebound_ac, path=line_path)
    assert (
        build_move_refusal(old_line, new_line_ac, before=before, after=before) == "secrets_widened"
    )


def test_m3_secret_channel_preserves_exact_non_nfc_unicode_and_crlf_bytes(tmp_path: Path) -> None:
    raw_secret = "pass-e\u0301-line1\r\nline2\rline3"
    store = FileProviderSecretStore(tmp_path / "custody")
    ref = store.store_next("demo", "exact", raw_secret)
    assert store.resolve(ref) == raw_secret

    # CLI --from-file also preserves internal CRLF and standalone CR (only strips trailing newline).
    src_file = tmp_path / "secret.txt"
    src_file.write_bytes((raw_secret + "\n").encode("utf-8"))
    runner = CliRunner()
    state_root = tmp_path / "cli-state"
    res = runner.invoke(
        cli,
        [
            "secret",
            "set",
            "demo/cliexact",
            "--from-file",
            str(src_file),
            "--state-root",
            str(state_root),
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    cli_store = FileProviderSecretStore(
        state_root / "daemon" / "provider-secrets", anchor=state_root
    )
    cli_ref = ProviderSecretReference(
        realm="demo", name="cliexact", epoch="1", resolver_kind="file"
    )
    assert cli_store.resolve(cli_ref) == raw_secret

    registry = ProviderSecretResolverRegistry((store,))
    plan = registry.build_plan({"api_token": LineSecretRef(realm="demo", name="exact")})
    resolved = registry.resolve(plan)
    assert resolved["demo/exact"] == raw_secret

    with _open_secret_channel({"api_token": raw_secret}, join_timeout_seconds=5.0) as fd:
        assert fd is not None
        with os.fdopen(fd, "rb") as handle:
            received = json.loads(handle.read().decode("utf-8"))
    assert received == {"api_token": raw_secret}
    assert "\r\n" in received["api_token"]
    assert "\rline3" in received["api_token"]
    assert "e\u0301" in received["api_token"]


def test_r2_case_distinct_credentials_and_epochs_isolated(tmp_path: Path) -> None:
    store = FileProviderSecretStore(tmp_path / "custody")
    ref_lo = store.store_next("demo", "lower", "val-lower")
    ref_up = store.store_next("demo", "LOWER", "val-UPPER")
    assert ref_lo.epoch == "1"
    assert ref_up.epoch == "1"
    assert store.resolve(ref_lo) == "val-lower"
    assert store.resolve(ref_up) == "val-UPPER"

    # Case-distinct explicit epochs on the same credential also stay isolated.
    ref_va = store.store_next("demo", "lower", "val-va", epoch="va")
    ref_vA = store.store_next("demo", "lower", "val-vA", epoch="vA")
    assert store.resolve(ref_va) == "val-va"
    assert store.resolve(ref_vA) == "val-vA"

    listed = [(r.ref, r.epoch, r.active) for r in store.list()]
    assert ("demo/lower", "1", False) in listed
    assert ("demo/lower", "va", False) in listed
    assert ("demo/lower", "vA", True) in listed
    assert ("demo/LOWER", "1", True) in listed

    # Removing demo/LOWER must leave demo/lower completely intact.
    assert store.delete("demo", "LOWER") == ("1",)
    assert store.active_epoch("demo", "LOWER") is None
    assert store.active_epoch("demo", "lower") == "vA"
    assert store.resolve(ref_lo) == "val-lower"
    assert store.resolve(ref_va) == "val-va"
    assert store.resolve(ref_vA) == "val-vA"


def test_r2_failed_write_metadata_error_never_becomes_active_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custody = tmp_path / "custody"
    store = FileProviderSecretStore(custody)

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("simulated disk full during metadata commit")

    monkeypatch.setattr(store, "_write_meta", boom)
    with pytest.raises(OSError, match="simulated disk full"):
        store.store_next("demo", "key", "uncommitted-val")

    # Reopening the store must NOT see epoch 1 as active, existing, listed, or resolvable.
    reopened = FileProviderSecretStore(custody)
    assert reopened.active_epoch("demo", "key") is None
    assert reopened.list() == ()
    ref1 = ProviderSecretReference(realm="demo", name="key", epoch="1", resolver_kind="file")
    assert reopened.exists(ref1) is False
    with pytest.raises(ProviderLocalRuntimeRefused) as res_exc:
        reopened.resolve(ref1)
    assert res_exc.value.code == "secret_epoch_unavailable"

    # Even if an uncommitted orphan file survived a hard crash (SIGKILL), admission stays
    # strictly metadata-authoritative and a subsequent store_next explicitly recovers it.
    orphan = reopened.material_path(ref1)
    orphan.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    orphan.write_bytes(b"crashed-orphan")
    assert reopened.active_epoch("demo", "key") is None
    assert reopened.exists(ref1) is False
    recovered = reopened.store_next("demo", "key", "clean-v1")
    assert recovered.epoch == "1"
    assert reopened.active_epoch("demo", "key") == "1"
    assert reopened.resolve(recovered) == "clean-v1"


def test_r2_file_admission_is_o1_independent_of_rotation_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Active-epoch lookup + availability check must be constant O(1) across BOTH
    # filesystem calls AND metadata/sort work (zero full-history reads or sort keys).
    import cruxible_core.providers.provider_local_runtime as plr

    orig_lstat = os.lstat

    work_counts: list[tuple[int, int, int, int]] = []
    orig_loads = json.loads
    orig_sort_key = plr._epoch_sort_key

    for n_epochs in (5, 50):
        store = FileProviderSecretStore(tmp_path / f"custody-o1-{n_epochs}")
        for idx in range(n_epochs):
            store.store_next("demo", "rot", f"secret-{idx}")
        registry = ProviderSecretResolverRegistry((store,))
        lstat_n = 0
        loads_n = 0
        sort_n = 0
        read_meta_n = 0
        orig_read_meta = store._read_meta

        def counting_lstat(*args: Any, **kwargs: Any) -> Any:
            nonlocal lstat_n
            lstat_n += 1
            return orig_lstat(*args, **kwargs)

        def counting_loads(*args: Any, **kwargs: Any) -> Any:
            nonlocal loads_n
            loads_n += 1
            return orig_loads(*args, **kwargs)

        def counting_sort_key(epoch: str) -> Any:
            nonlocal sort_n
            sort_n += 1
            return orig_sort_key(epoch)

        def counting_read_meta(*args: Any, **kwargs: Any) -> Any:
            nonlocal read_meta_n
            read_meta_n += 1
            return orig_read_meta(*args, **kwargs)

        monkeypatch.setattr(os, "lstat", counting_lstat)
        monkeypatch.setattr(json, "loads", counting_loads)
        monkeypatch.setattr(plr, "_epoch_sort_key", counting_sort_key)
        monkeypatch.setattr(store, "_read_meta", counting_read_meta)
        try:
            plan = registry.build_plan({"token": LineSecretRef(realm="demo", name="rot")})
        finally:
            monkeypatch.setattr(os, "lstat", orig_lstat)
            monkeypatch.setattr(json, "loads", orig_loads)
            monkeypatch.setattr(plr, "_epoch_sort_key", orig_sort_key)
            monkeypatch.setattr(store, "_read_meta", orig_read_meta)
        assert plan.references[0].epoch == str(n_epochs)
        work_counts.append((lstat_n, loads_n, sort_n, read_meta_n))

    assert work_counts[0] == work_counts[1]
    assert work_counts[0] == (5, 1, 0, 0)

    # Environment resolver must also do O(1) work (zero sort-key calls) for 5 vs 50
    # retained epochs of the SAME credential.
    env_sort_counts: list[int] = []
    for n_epochs in (5, 50):
        env_map = {
            provider_environment_secret_key(
                ProviderSecretReference(
                    realm="demo", name="envrot", epoch=str(i), resolver_kind="environment"
                )
            ): f"v-{i}"
            for i in range(1, n_epochs + 1)
        }
        env_res = EnvironmentProviderSecretResolver(env_map)
        reg = ProviderSecretResolverRegistry((env_res,))
        env_sort_n = 0

        def counting_env_sort(epoch: str) -> Any:
            nonlocal env_sort_n
            env_sort_n += 1
            return orig_sort_key(epoch)

        monkeypatch.setattr(plr, "_epoch_sort_key", counting_env_sort)
        try:
            plan = reg.build_plan(
                {"token": LineSecretRef(realm="demo", name="envrot", resolver_kind="environment")}
            )
        finally:
            monkeypatch.setattr(plr, "_epoch_sort_key", orig_sort_key)
        assert plan.references[0].epoch == str(n_epochs)
        env_sort_counts.append(env_sort_n)
    assert env_sort_counts == [0, 0]


def test_r3_non_nfc_identifiers_refused_preventing_canonical_plan_collision(tmp_path: Path) -> None:
    store = FileProviderSecretStore(tmp_path / "custody")
    nfc_ref = store.store_next("demo", "a", "val-nfc", epoch="caf\u00e9")
    assert nfc_ref.epoch == "caf\u00e9"

    # Non-NFC NFD spelling must refuse at store, contract, and CLI boundaries.
    with pytest.raises((ValidationError, ProviderLocalRuntimeRefused)):
        store.store_next("demo", "a", "val-nfd", epoch="cafe\u0301")
    with pytest.raises(ValidationError):
        ProviderSecretReference(realm="demo", name="a", epoch="cafe\u0301", resolver_kind="file")
    with pytest.raises(ValidationError):
        LineSecretRef(realm="demo", name="cafe\u0301")

    runner = CliRunner()
    cli_nfd = runner.invoke(
        cli,
        [
            "secret",
            "set",
            "demo/a",
            "--epoch",
            "cafe\u0301",
            "--from-stdin",
            "--state-root",
            str(tmp_path / "cli"),
        ],
        input="tok\n",
    )
    assert cli_nfd.exit_code != 0


def test_r3_interrupted_rotation_fsync_and_deletion_reconciliation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Inject directory fsync failure right after rotation metadata rename (1 -> 2).
    custody = tmp_path / "custody-rot"
    store = FileProviderSecretStore(custody)
    ref1 = store.store_next("demo", "key", "v1")
    assert ref1.epoch == "1"

    orig_fsync = os.fsync
    orig_replace = os.replace
    saw_meta_replace = False
    meta_filename = store._meta_filename("demo", "key")

    def tracking_replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal saw_meta_replace
        orig_replace(src, dst, *args, **kwargs)
        if dst == meta_filename:
            saw_meta_replace = True

    def failing_dir_fsync(fd: int) -> None:
        if saw_meta_replace and stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("simulated directory fsync error after rename")
        orig_fsync(fd)

    monkeypatch.setattr(os, "replace", tracking_replace)
    monkeypatch.setattr(os, "fsync", failing_dir_fsync)
    with pytest.raises(OSError, match="simulated directory fsync error"):
        store.store_next("demo", "key", "v2")
    monkeypatch.setattr(os, "replace", orig_replace)
    monkeypatch.setattr(os, "fsync", orig_fsync)

    # Reopen: list(), active_epoch(), exists(2), and resolve(2) must ALL agree on epoch 2.
    reopened = FileProviderSecretStore(custody)
    ref2 = ProviderSecretReference(realm="demo", name="key", epoch="2", resolver_kind="file")
    assert reopened.active_epoch("demo", "key") == "2"
    assert reopened.exists(ref2) is True
    assert reopened.resolve(ref2) == "v2"
    assert reopened.resolve(ref1) == "v1"
    listed = [(r.epoch, r.active) for r in reopened.list()]
    assert listed == [("1", False), ("2", True)]

    # 2. Inject metadata-write failure during delete() of the only epoch:
    # existing material must remain intact and retrying delete() must converge cleanly.
    custody_del = tmp_path / "custody-del"
    del_store = FileProviderSecretStore(custody_del)
    only_ref = del_store.store_next("demo", "only", "val-only")
    orig_write_meta = del_store._write_meta

    def boom_meta(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("simulated metadata write error during delete")

    monkeypatch.setattr(del_store, "_write_meta", boom_meta)
    with pytest.raises(OSError, match="simulated metadata write error"):
        del_store.delete("demo", "only")
    monkeypatch.setattr(del_store, "_write_meta", orig_write_meta)

    assert del_store.active_epoch("demo", "only") == "1"
    assert del_store.exists(only_ref) is True
    assert del_store.resolve(only_ref) == "val-only"
    assert del_store.delete("demo", "only") == ("1",)
    assert del_store.active_epoch("demo", "only") is None
    assert del_store.exists(only_ref) is False
    assert del_store.list() == ()

    # 3. Missing item directory out-of-band still reconciles metadata on delete().
    custody_ghost = tmp_path / "custody-ghost"
    ghost_store = FileProviderSecretStore(custody_ghost)
    ghost_ref = ghost_store.store_next("demo", "ghost", "val-ghost")
    ghost_mat = ghost_store.material_path(ghost_ref)
    ghost_mat.unlink()
    ghost_mat.parent.rmdir()
    assert ghost_store.delete("demo", "ghost") == ("1",)
    assert ghost_store.list() == ()
    assert ghost_store.active_epoch("demo", "ghost") is None


def test_r4_active_pointer_rename_eio_reconciles_on_reopen_for_delete_and_rotate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    orig_replace = os.replace

    # 1. EIO on the second os.replace (into .meta/active) during delete() of epoch 1.
    del_custody = tmp_path / "custody-del-eio"
    del_store = FileProviderSecretStore(del_custody)
    ref1 = del_store.store_next("demo", "delkey", "secret-1")
    meta_filename = del_store._meta_filename("demo", "delkey")
    replace_count = 0

    def fail_second_replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal replace_count
        if dst == meta_filename:
            replace_count += 1
            if replace_count == 2:
                raise OSError(errno.EIO, "simulated EIO on active pointer rename")
        orig_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", fail_second_replace)
    with pytest.raises(OSError, match="simulated EIO"):
        del_store.delete("demo", "delkey")
    monkeypatch.setattr(os, "replace", orig_replace)

    # Reopen and query active_epoch() FIRST (before list/delete): must reconcile pending
    # deletion so active_epoch, exists, resolve, and list ALL agree epoch 1 is gone.
    reopened_del = FileProviderSecretStore(del_custody)
    assert reopened_del.active_epoch("demo", "delkey") is None
    assert reopened_del.exists(ref1) is False
    with pytest.raises(ProviderLocalRuntimeRefused) as res_exc:
        reopened_del.resolve(ref1)
    assert res_exc.value.code == "secret_epoch_unavailable"
    assert reopened_del.list() == ()

    # 2. Same EIO on .meta/active rename during rotation 1 -> 2.
    rot_custody = tmp_path / "custody-rot-eio"
    rot_store = FileProviderSecretStore(rot_custody)
    rot_ref1 = rot_store.store_next("demo", "rotkey", "v1")
    rot_meta_filename = rot_store._meta_filename("demo", "rotkey")
    rot_replace_count = 0

    def fail_rot_active_replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal rot_replace_count
        if dst == rot_meta_filename:
            rot_replace_count += 1
            if rot_replace_count == 2:
                raise OSError(errno.EIO, "simulated EIO on rotation active rename")
        orig_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", fail_rot_active_replace)
    with pytest.raises(OSError, match="simulated EIO"):
        rot_store.store_next("demo", "rotkey", "v2")
    monkeypatch.setattr(os, "replace", orig_replace)

    # Reopen and build_plan() FIRST: must reconcile pending rotation and select epoch 2.
    reopened_rot = FileProviderSecretStore(rot_custody)
    registry = ProviderSecretResolverRegistry((reopened_rot,))
    plan = registry.build_plan({"tok": LineSecretRef(realm="demo", name="rotkey")})
    assert plan.references[0].epoch == "2"
    rot_ref2 = ProviderSecretReference(realm="demo", name="rotkey", epoch="2", resolver_kind="file")
    assert reopened_rot.active_epoch("demo", "rotkey") == "2"
    assert reopened_rot.exists(rot_ref2) is True
    assert reopened_rot.resolve(rot_ref2) == "v2"
    assert reopened_rot.resolve(rot_ref1) == "v1"
    assert [(r.epoch, r.active) for r in reopened_rot.list()] == [("1", False), ("2", True)]


def test_r4_environment_resolver_ignores_non_canonical_key_spellings() -> None:
    ref = ProviderSecretReference(
        realm="demo", name="envkey", epoch="1", resolver_kind="environment"
    )
    canonical = provider_environment_secret_key(ref)
    assert canonical.endswith("_1_31")
    leading_zero = canonical.removesuffix("_1_31") + "_01_31"

    ref_a = ProviderSecretReference(
        realm="demo", name="envkey", epoch="j", resolver_kind="environment"
    )
    canonical_a = provider_environment_secret_key(ref_a)
    assert canonical_a.endswith("_1_6a")
    uppercase_hex = canonical_a.removesuffix("_1_6a") + "_1_6A"

    resolver = EnvironmentProviderSecretResolver(
        {leading_zero: "bad-zero", uppercase_hex: "bad-upper"}
    )
    assert resolver.active_epoch("demo", "envkey") is None
    assert resolver.exists(ref) is False
    assert resolver.exists(ref_a) is False
    registry = ProviderSecretResolverRegistry((resolver,))
    with pytest.raises(ProviderLocalRuntimeRefused) as exc:
        registry.build_plan(
            {"tok": LineSecretRef(realm="demo", name="envkey", resolver_kind="environment")}
        )
    assert exc.value.code == "secret_epoch_unavailable"


def test_r5_interrupt_after_meta_rename_fsync_ordering_and_enospc_on_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    orig_replace = os.replace
    orig_fsync = os.fsync
    orig_unlink = os.unlink

    # 1a. KeyboardInterrupt right after authoritative os.replace during delete():
    # pending marker MUST stay in place so reopen reconciles deletion cleanly.
    del_custody = tmp_path / "r5-del-sigint"
    del_store = FileProviderSecretStore(del_custody)
    ref1 = del_store.store_next("demo", "key", "secret-1")
    meta_name = del_store._meta_filename("demo", "key")

    def interrupt_after_meta_replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        orig_replace(src, dst, *args, **kwargs)
        if dst == meta_name:
            raise KeyboardInterrupt("simulated SIGINT immediately after os.replace")

    monkeypatch.setattr(os, "replace", interrupt_after_meta_replace)
    with pytest.raises(KeyboardInterrupt):
        del_store.delete("demo", "key")
    monkeypatch.setattr(os, "replace", orig_replace)

    # Pending marker MUST still exist before reopen.
    pending_dir = del_custody / ".meta" / ".pending"
    assert list(pending_dir.iterdir()) != []
    reopened_del = FileProviderSecretStore(del_custody)
    assert reopened_del.active_epoch("demo", "key") is None
    assert reopened_del.exists(ref1) is False
    with pytest.raises(ProviderLocalRuntimeRefused) as del_exc:
        reopened_del.resolve(ref1)
    assert del_exc.value.code == "secret_epoch_unavailable"
    assert reopened_del.list() == ()

    # 1b. KeyboardInterrupt right after authoritative os.replace during rotation 1 -> 2:
    # pending marker MUST stay and epoch 2 material MUST NOT be unlinked.
    rot_custody = tmp_path / "r5-rot-sigint"
    rot_store = FileProviderSecretStore(rot_custody)
    rot_ref1 = rot_store.store_next("demo", "rot", "v1")
    rot_meta_name = rot_store._meta_filename("demo", "rot")

    def interrupt_after_rot_replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        orig_replace(src, dst, *args, **kwargs)
        if dst == rot_meta_name:
            raise KeyboardInterrupt("simulated SIGINT immediately after rotation os.replace")

    monkeypatch.setattr(os, "replace", interrupt_after_rot_replace)
    with pytest.raises(KeyboardInterrupt):
        rot_store.store_next("demo", "rot", "v2")
    monkeypatch.setattr(os, "replace", orig_replace)

    assert list((rot_custody / ".meta" / ".pending").iterdir()) != []
    reopened_rot = FileProviderSecretStore(rot_custody)
    rot_ref2 = ProviderSecretReference(realm="demo", name="rot", epoch="2", resolver_kind="file")
    assert reopened_rot.active_epoch("demo", "rot") == "2"
    assert reopened_rot.exists(rot_ref2) is True
    assert reopened_rot.resolve(rot_ref2) == "v2"
    assert reopened_rot.resolve(rot_ref1) == "v1"
    assert [(r.epoch, r.active) for r in reopened_rot.list()] == [("1", False), ("2", True)]

    # 2. Verify all modified directories are fsynced BEFORE the pending marker is unlinked.
    sync_custody = tmp_path / "r5-fsync-order"
    sync_store = FileProviderSecretStore(sync_custody)
    sync_store.store_next("demo", "sync", "v1")
    digest = sync_store._meta_filename("demo", "sync").removesuffix(".json")

    def dir_inodes(*paths: Path) -> set[tuple[int, int]]:
        out: set[tuple[int, int]] = set()
        for p in paths:
            st = os.stat(p)
            out.add((st.st_dev, st.st_ino))
        return out

    # Trace rotation 1 -> 2.
    synced_before_clear: set[tuple[int, int]] = set()
    pending_cleared = False

    def trace_fsync(fd: int) -> None:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode) and not pending_cleared:
            synced_before_clear.add((st.st_dev, st.st_ino))
        orig_fsync(fd)

    def trace_unlink(path_arg: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal pending_cleared
        if path_arg == digest:
            pending_cleared = True
        orig_unlink(path_arg, *args, **kwargs)

    monkeypatch.setattr(os, "fsync", trace_fsync)
    monkeypatch.setattr(os, "unlink", trace_unlink)
    sync_store.store_next("demo", "sync", "v2")
    monkeypatch.setattr(os, "fsync", orig_fsync)
    monkeypatch.setattr(os, "unlink", orig_unlink)
    assert pending_cleared is True
    expected_rot_dirs = dir_inodes(
        sync_custody / ".meta",
        sync_custody / ".meta" / "active",
        sync_custody / ".meta" / "live",
        sync_custody / ".meta" / "live" / digest,
        sync_custody / "items" / digest,
    )
    assert expected_rot_dirs <= synced_before_clear

    # Trace deletion of all epochs.
    del_synced: set[tuple[int, int]] = set()
    pending_cleared = False
    expected_del_dirs = dir_inodes(
        sync_custody / ".meta",
        sync_custody / ".meta" / "active",
        sync_custody / ".meta" / "live",
        sync_custody / ".meta" / "live" / digest,
        sync_custody / "items",
        sync_custody / "items" / digest,
    )

    def trace_del_fsync(fd: int) -> None:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode) and not pending_cleared:
            del_synced.add((st.st_dev, st.st_ino))
        orig_fsync(fd)

    monkeypatch.setattr(os, "fsync", trace_del_fsync)
    monkeypatch.setattr(os, "unlink", trace_unlink)
    sync_store.delete("demo", "sync")
    monkeypatch.setattr(os, "fsync", orig_fsync)
    monkeypatch.setattr(os, "unlink", orig_unlink)
    assert pending_cleared is True
    assert expected_del_dirs <= del_synced

    # 3. ENOSPC during pending-marker creation leaves ZERO new secret bytes on disk.
    enospc_custody = tmp_path / "r5-enospc"
    enospc_store = FileProviderSecretStore(enospc_custody)
    enospc_store.store_next("demo", "space", "v1-material")

    def fail_pending(*_args: Any, **_kwargs: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(enospc_store, "_set_pending", fail_pending)
    with pytest.raises(OSError, match="No space left on device"):
        enospc_store.store_next("demo", "space", "UNPUBLISHED-SECRET-BYTES")

    reopened_space = FileProviderSecretStore(enospc_custody)
    assert reopened_space.delete("demo", "space") == ("1",)
    assert reopened_space.list() == ()
    for file_path in enospc_custody.rglob("*"):
        if file_path.is_file():
            assert b"UNPUBLISHED-SECRET-BYTES" not in file_path.read_bytes()


def test_r6_meta_fsync_before_unlink_tmp_staging_reconciliation_and_rollback_eio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    orig_fsync = os.fsync
    orig_unlink = os.unlink
    orig_link = os.link
    orig_replace = os.replace

    # 1. During delete(), fsync(.meta) MUST precede material unlink; failing fsync(.meta)
    # leaves material intact so a rollback to prior .meta never loses material.
    del_custody = tmp_path / "r6-del-meta-sync"
    del_store = FileProviderSecretStore(del_custody)
    ref1 = del_store.store_next("demo", "key", "durable-v1")
    mat_path = del_store.material_path(ref1)
    meta_ino = (os.stat(del_custody / ".meta").st_dev, os.stat(del_custody / ".meta").st_ino)
    meta_name = del_store._meta_filename("demo", "key")
    saw_meta_replace = False

    def track_replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal saw_meta_replace
        orig_replace(src, dst, *args, **kwargs)
        if dst == meta_name:
            saw_meta_replace = True

    def fail_meta_fsync(fd: int) -> None:
        st = os.fstat(fd)
        if saw_meta_replace and (st.st_dev, st.st_ino) == meta_ino:
            raise OSError(errno.EIO, "simulated fsync(.meta) failure during delete")
        orig_fsync(fd)

    monkeypatch.setattr(os, "replace", track_replace)
    monkeypatch.setattr(os, "fsync", fail_meta_fsync)
    with pytest.raises(OSError, match="simulated fsync"):
        del_store.delete("demo", "key")
    monkeypatch.setattr(os, "replace", orig_replace)
    monkeypatch.setattr(os, "fsync", orig_fsync)

    # Material file MUST still exist on disk because fsync(.meta) failed before unlink!
    assert mat_path.exists()
    assert mat_path.read_bytes() == b"durable-v1"
    # Reopen reconciles the committed deletion metadata and removes the file cleanly.
    reopened_del = FileProviderSecretStore(del_custody)
    assert reopened_del.active_epoch("demo", "key") is None
    assert reopened_del.exists(ref1) is False
    assert not mat_path.exists()

    # 2. Stopped writer right before os.link leaves plaintext in .tmp/<digest>/stage-*;
    # reopening and reconciling removes ALL unpublished staging bytes from .tmp/.
    tmp_custody = tmp_path / "r6-tmp-killed"
    tmp_store = FileProviderSecretStore(tmp_custody)
    tmp_store.store_next("demo", "stage", "v1-ok")

    def simulate_kill_before_link(*_args: Any, **_kwargs: Any) -> None:
        # Leave staging file behind as if SIGKILLed right before os.link (skip finally).
        raise BaseException("hard kill before link")

    # Simulate SIGKILL: stage under .tmp/<digest>/stage-orphan with pending marker set.
    digest = tmp_store._meta_filename("demo", "stage").removesuffix(".json")
    (tmp_custody / ".meta" / ".pending").mkdir(parents=True, exist_ok=True, mode=0o700)
    (tmp_custody / ".meta" / ".pending" / digest).write_bytes(b"")
    stage_dir = tmp_custody / ".tmp" / digest
    stage_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    (stage_dir / "stage-killed").write_bytes(b"STOPPED-WRITER-PLAINTEXT")

    reopened_tmp = FileProviderSecretStore(tmp_custody)
    assert reopened_tmp.active_epoch("demo", "stage") == "1"
    assert reopened_tmp.delete("demo", "stage") == ("1",)
    assert reopened_tmp.list() == ()
    for file_path in tmp_custody.rglob("*"):
        if file_path.is_file():
            assert b"STOPPED-WRITER-PLAINTEXT" not in file_path.read_bytes()
    assert orig_link is os.link

    # 3. Failed rollback (ENOSPC on active staging + EIO on rollback unlink) keeps pending
    # marker so reopening reconciles and removes the unpublished epoch 2 file.
    rb_custody = tmp_path / "r6-rollback-eio"
    rb_store = FileProviderSecretStore(rb_custody)
    rb_store.store_next("demo", "rb", "v1-rb")
    ref2 = ProviderSecretReference(realm="demo", name="rb", epoch="2", resolver_kind="file")
    rb_mat2 = rb_store.material_path(ref2)
    orig_stage = rb_store._stage_json_file

    def enospc_on_active_stage(parent_fd: int, payload_obj: dict[str, Any]) -> str:
        if "live_epochs" not in payload_obj:
            raise OSError(errno.ENOSPC, "No space left staging active pointer")
        return orig_stage(parent_fd, payload_obj)

    def eio_on_epoch2_unlink(path_arg: Any, *args: Any, **kwargs: Any) -> None:
        if path_arg == rb_mat2.name:
            raise OSError(errno.EIO, "simulated EIO unlinking epoch 2 during rollback")
        orig_unlink(path_arg, *args, **kwargs)

    monkeypatch.setattr(rb_store, "_stage_json_file", enospc_on_active_stage)
    monkeypatch.setattr(os, "unlink", eio_on_epoch2_unlink)
    with pytest.raises(OSError, match="No space left"):
        rb_store.store_next("demo", "rb", "FAILED-ROLLBACK-SECRET")
    monkeypatch.setattr(rb_store, "_stage_json_file", orig_stage)
    monkeypatch.setattr(os, "unlink", orig_unlink)

    # Pending marker MUST still exist because rollback unlink failed!
    rb_digest = rb_store._meta_filename("demo", "rb").removesuffix(".json")
    assert (rb_custody / ".meta" / ".pending" / rb_digest).exists()
    assert rb_mat2.exists()

    # Reopening and reading/deleting reconciles and removes the unpublished epoch 2 file.
    reopened_rb = FileProviderSecretStore(rb_custody)
    assert reopened_rb.active_epoch("demo", "rb") == "1"
    assert not rb_mat2.exists()
    assert reopened_rb.delete("demo", "rb") == ("1",)
    assert reopened_rb.list() == ()
    for file_path in rb_custody.rglob("*"):
        if file_path.is_file():
            assert b"FAILED-ROLLBACK-SECRET" not in file_path.read_bytes()


def test_r7_staging_fsync_failure_and_first_write_parent_dir_fsyncs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    orig_fsync = os.fsync
    orig_unlink = os.unlink

    # 1. Inject EIO into fsync(.tmp/<digest>) and fsync(.tmp) during rotation 1 -> 2:
    # store_next() MUST propagate the error and retain .meta/.pending/<digest>.
    tmp_err_custody = tmp_path / "r7-tmp-fsync-eio"
    tmp_err_store = FileProviderSecretStore(tmp_err_custody)
    tmp_err_store.store_next("demo", "key", "v1-ok")
    digest = tmp_err_store._meta_filename("demo", "key").removesuffix(".json")
    tmp_root = tmp_err_custody / ".tmp"
    tmp_root_ino = (os.stat(tmp_root).st_dev, os.stat(tmp_root).st_ino)

    def fail_tmp_fsync(fd: int) -> None:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            ino = (st.st_dev, st.st_ino)
            stage_dir = tmp_root / digest
            stage_ino = (
                (os.stat(stage_dir).st_dev, os.stat(stage_dir).st_ino)
                if stage_dir.exists()
                else None
            )
            if ino == tmp_root_ino or (stage_ino is not None and ino == stage_ino):
                raise OSError(errno.EIO, "simulated EIO on .tmp directory fsync")
        orig_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_tmp_fsync)
    with pytest.raises(OSError, match="simulated EIO on .tmp"):
        tmp_err_store.store_next("demo", "key", "UNSYNCED-TMP-SECRET")
    monkeypatch.setattr(os, "fsync", orig_fsync)

    # Pending marker MUST still be present because staging cleanup fsync failed.
    assert (tmp_err_custody / ".meta" / ".pending" / digest).exists()
    reopened = FileProviderSecretStore(tmp_err_custody)
    assert reopened.active_epoch("demo", "key") == "1"
    assert reopened.delete("demo", "key") == ("1",)
    assert reopened.list() == ()
    for file_path in tmp_err_custody.rglob("*"):
        if file_path.is_file():
            assert b"UNSYNCED-TMP-SECRET" not in file_path.read_bytes()

    # 2. On the VERY FIRST write to a fresh custody store, newly created directories
    # (.meta, items, .tmp in root; .meta/live in .meta) MUST be fsynced in their parent
    # directories BEFORE .meta/.pending/<digest> is unlinked.
    fresh_custody = tmp_path / "r7-first-write-sync"
    fresh_store = FileProviderSecretStore(fresh_custody)
    fresh_digest = fresh_store._meta_filename("demo", "first").removesuffix(".json")
    root_ino = (os.stat(fresh_custody).st_dev, os.stat(fresh_custody).st_ino)

    events: list[tuple[str, tuple[int, int] | str]] = []
    live_created_before_clear = False
    meta_synced_after_live_created = False
    root_synced_after_items_created = False
    pending_cleared = False

    def trace_first_fsync(fd: int) -> None:
        nonlocal meta_synced_after_live_created, root_synced_after_items_created
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode) and not pending_cleared:
            ino = (st.st_dev, st.st_ino)
            events.append(("fsync", ino))
            if (
                ino == root_ino
                and (fresh_custody / "items").exists()
                and (fresh_custody / ".meta").exists()
            ):
                root_synced_after_items_created = True
            meta_dir = fresh_custody / ".meta"
            if meta_dir.exists():
                meta_ino = (os.stat(meta_dir).st_dev, os.stat(meta_dir).st_ino)
                if ino == meta_ino and (meta_dir / "live").exists():
                    meta_synced_after_live_created = True
        orig_fsync(fd)

    def trace_first_unlink(path_arg: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal pending_cleared, live_created_before_clear
        if path_arg == fresh_digest:
            live_created_before_clear = (fresh_custody / ".meta" / "live").exists()
            pending_cleared = True
        orig_unlink(path_arg, *args, **kwargs)

    monkeypatch.setattr(os, "fsync", trace_first_fsync)
    monkeypatch.setattr(os, "unlink", trace_first_unlink)
    fresh_store.store_next("demo", "first", "first-secret")
    monkeypatch.setattr(os, "fsync", orig_fsync)
    monkeypatch.setattr(os, "unlink", orig_unlink)

    assert pending_cleared is True
    assert live_created_before_clear is True
    assert root_synced_after_items_created is True
    assert meta_synced_after_live_created is True


def test_r8_post_rmdir_tmp_fsync_and_retried_init_anchor_fsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    orig_fsync = os.fsync
    orig_rmdir = os.rmdir

    # 1. Persistent EIO into fsync(.tmp) specifically AFTER rmdir(.tmp/<digest>) during rotation:
    # rollback must NOT skip fsync(.tmp) or clear .meta/.pending/<digest>.
    custody = tmp_path / "r8-post-rmdir-eio"
    store = FileProviderSecretStore(custody)
    store.store_next("demo", "key", "v1-ok")
    digest = store._meta_filename("demo", "key").removesuffix(".json")
    tmp_root = custody / ".tmp"
    tmp_ino = (os.stat(tmp_root).st_dev, os.stat(tmp_root).st_ino)
    saw_rmdir = False

    def track_rmdir(path_arg: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal saw_rmdir
        orig_rmdir(path_arg, *args, **kwargs)
        if path_arg == digest:
            saw_rmdir = True

    def fail_tmp_fsync_after_rmdir(fd: int) -> None:
        st = os.fstat(fd)
        if saw_rmdir and stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) == tmp_ino:
            raise OSError(errno.EIO, "persistent EIO on fsync(.tmp) after rmdir")
        orig_fsync(fd)

    monkeypatch.setattr(os, "rmdir", track_rmdir)
    monkeypatch.setattr(os, "fsync", fail_tmp_fsync_after_rmdir)
    with pytest.raises(OSError, match="persistent EIO on fsync"):
        store.store_next("demo", "key", "UNSYNCED-RMDIR-SECRET")
    monkeypatch.setattr(os, "rmdir", orig_rmdir)
    monkeypatch.setattr(os, "fsync", orig_fsync)

    assert saw_rmdir is True
    assert (custody / ".meta" / ".pending" / digest).exists()
    reopened = FileProviderSecretStore(custody)
    assert reopened.active_epoch("demo", "key") == "1"
    assert reopened.delete("demo", "key") == ("1",)
    assert reopened.list() == ()
    for file_path in custody.rglob("*"):
        if file_path.is_file():
            assert b"UNSYNCED-RMDIR-SECRET" not in file_path.read_bytes()

    # 2. Inject EIO on anchor fsync during initial root creation; retried FileProviderSecretStore
    # initialization MUST still fsync the anchor directory even though the root dir already exists.
    anchor = tmp_path / "r8-anchor"
    anchor.mkdir()
    anchor_ino = (os.stat(anchor).st_dev, os.stat(anchor).st_ino)
    target_root = anchor / "custody"

    def fail_anchor_fsync(fd: int) -> None:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) == anchor_ino:
            raise OSError(errno.EIO, "simulated EIO on anchor fsync")
        orig_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_anchor_fsync)
    with pytest.raises(OSError, match="simulated EIO on anchor"):
        FileProviderSecretStore(target_root, anchor=anchor)
    monkeypatch.setattr(os, "fsync", orig_fsync)
    assert target_root.is_dir()

    anchor_synced_on_retry = False

    def trace_retry_fsync(fd: int) -> None:
        nonlocal anchor_synced_on_retry
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) == anchor_ino:
            anchor_synced_on_retry = True
        orig_fsync(fd)

    monkeypatch.setattr(os, "fsync", trace_retry_fsync)
    retried = FileProviderSecretStore(target_root, anchor=anchor)
    monkeypatch.setattr(os, "fsync", orig_fsync)
    assert anchor_synced_on_retry is True
    assert retried.store_next("demo", "ok", "val").epoch == "1"


def test_r9_new_state_root_parent_fsync_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    orig_fsync = os.fsync
    parent_dir = tmp_path / "r9-parent"
    parent_dir.mkdir()
    parent_ino = (os.stat(parent_dir).st_dev, os.stat(parent_dir).st_ino)
    new_state = parent_dir / "nested" / "fresh-state"

    # 1. CLI `secret set` with a nonexistent --state-root must fsync the existing parent
    # directory and every newly created ancestor directory before acknowledging epoch 1.
    synced_inodes: set[tuple[int, int]] = set()

    def trace_fsync(fd: int) -> None:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            synced_inodes.add((st.st_dev, st.st_ino))
        orig_fsync(fd)

    monkeypatch.setattr(os, "fsync", trace_fsync)
    runner = CliRunner()
    res = runner.invoke(
        cli,
        ["secret", "set", "demo/key", "--from-stdin", "--state-root", str(new_state), "--json"],
        input="tok-r9\n",
    )
    monkeypatch.setattr(os, "fsync", orig_fsync)
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["epoch"] == "1"
    nested_ino = (os.stat(parent_dir / "nested").st_dev, os.stat(parent_dir / "nested").st_ino)
    state_ino = (os.stat(new_state).st_dev, os.stat(new_state).st_ino)
    assert parent_ino in synced_inodes
    assert nested_ino in synced_inodes
    assert state_ino in synced_inodes

    # 2. Failed parent fsync during state-root creation raises; retrying establishes durability.
    retry_parent = tmp_path / "r9-retry-parent"
    retry_parent.mkdir()
    retry_parent_ino = (os.stat(retry_parent).st_dev, os.stat(retry_parent).st_ino)
    retry_state = retry_parent / "state"

    def fail_parent_fsync(fd: int) -> None:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) == retry_parent_ino:
            raise OSError(errno.EIO, "simulated EIO syncing state-root parent")
        orig_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_parent_fsync)
    with pytest.raises(OSError, match="simulated EIO syncing state-root parent"):
        FileProviderSecretStore(retry_state / "daemon" / "provider-secrets", anchor=retry_state)
    monkeypatch.setattr(os, "fsync", orig_fsync)

    retry_synced = False

    def trace_retry(fd: int) -> None:
        nonlocal retry_synced
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) == retry_parent_ino:
            retry_synced = True
        orig_fsync(fd)

    monkeypatch.setattr(os, "fsync", trace_retry)
    retried = FileProviderSecretStore(
        retry_state / "daemon" / "provider-secrets", anchor=retry_state
    )
    monkeypatch.setattr(os, "fsync", orig_fsync)
    assert retry_synced is True
    assert retried.store_next("demo", "key", "val").epoch == "1"


def test_r10_interrupted_nested_anchor_retry_syncs_all_ancestors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orig_fsync = os.fsync
    parent = tmp_path / "r10-parent"
    parent.mkdir()
    parent_ino = (os.stat(parent).st_dev, os.stat(parent).st_ino)
    # Simulate an interrupted initializer that created `a` under `parent` and stopped
    # before syncing `parent` (leaving `a` existing while `b/state` do not yet exist).
    (parent / "a").mkdir()
    target_state = parent / "a" / "b" / "state"

    synced_inodes: set[tuple[int, int]] = set()

    def trace_fsync(fd: int) -> None:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            synced_inodes.add((st.st_dev, st.st_ino))
        orig_fsync(fd)

    monkeypatch.setattr(os, "fsync", trace_fsync)
    runner = CliRunner()
    res = runner.invoke(
        cli,
        ["secret", "set", "demo/key", "--from-stdin", "--state-root", str(target_state), "--json"],
        input="tok-r10\n",
    )
    monkeypatch.setattr(os, "fsync", orig_fsync)
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["epoch"] == "1"
    a_ino = (os.stat(parent / "a").st_dev, os.stat(parent / "a").st_ino)
    b_ino = (os.stat(parent / "a" / "b").st_dev, os.stat(parent / "a" / "b").st_ino)
    assert parent_ino in synced_inodes
    assert a_ino in synced_inodes
    assert b_ino in synced_inodes

    # Mode 0300 parent (write+execute, unreadable for O_RDONLY fsync): after an interrupted
    # initializer leaves `parent/a` behind, restart MUST fail instead of acknowledging epoch 1
    # without syncing `parent`.
    unreadable_parent = tmp_path / "r11-parent-0300"
    unreadable_parent.mkdir()
    (unreadable_parent / "a").mkdir()
    os.chmod(unreadable_parent, 0o300)
    try:
        target_0300 = unreadable_parent / "a" / "b" / "state"
        with pytest.raises(PermissionError):
            FileProviderSecretStore(target_0300 / "daemon" / "provider-secrets", anchor=target_0300)
        cli_0300 = runner.invoke(
            cli,
            [
                "secret",
                "set",
                "demo/key",
                "--from-stdin",
                "--state-root",
                str(target_0300),
                "--json",
            ],
            input="tok-r11\n",
        )
        assert cli_0300.exit_code != 0
    finally:
        os.chmod(unreadable_parent, 0o700)


def test_r2_bundle_limit_measured_on_exact_slot_keyed_child_payload(tmp_path: Path) -> None:
    store = FileProviderSecretStore(tmp_path / "custody")
    long_realm = "very-long-custody-realm-name"
    long_name = "very-long-custody-secret-name"
    slot = "k"
    # Value whose slot-keyed JSON '{"k":"aaa..."}' is EXACTLY MAX_PROVIDER_SECRET_BUNDLE_BYTES.
    overhead = len(json.dumps({slot: ""}, separators=(",", ":")).encode("utf-8"))
    exact_value = "a" * (MAX_PROVIDER_SECRET_BUNDLE_BYTES - overhead)
    store.store_next(long_realm, long_name, exact_value)
    registry = ProviderSecretResolverRegistry((store,))
    plan = registry.build_plan({slot: LineSecretRef(realm=long_realm, name=long_name)})
    resolved = registry.resolve(plan)
    assert resolved[f"{long_realm}/{long_name}"] == exact_value

    # One byte over the slot-keyed limit must refuse with secret_bundle_too_large.
    store.store_next(long_realm, long_name, exact_value + "b")
    plan_over = registry.build_plan({slot: LineSecretRef(realm=long_realm, name=long_name)})
    with pytest.raises(ProviderLocalRuntimeRefused) as over_exc:
        registry.resolve(plan_over)
    assert over_exc.value.code == "secret_bundle_too_large"


def test_m4_malformed_secret_slot_name_rejected_at_request_and_authoring_boundary() -> None:
    with pytest.raises(ValidationError):
        ProcedureRunRequest.model_validate(
            {"input": {}, "secrets": {"compute": {"Invalid-Name": "demo/a"}}}
        )
    with pytest.raises(ValidationError):
        LineInput.model_validate(
            {
                "kind": "line",
                "name": "bad.line",
                "procedure_name": PROCEDURE,
                "secrets": {"compute": {"Invalid-Name": "demo/a"}},
            }
        )
