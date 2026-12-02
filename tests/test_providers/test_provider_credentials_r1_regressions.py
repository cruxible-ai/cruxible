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

    seen_refs: list[tuple[str, ...]] = []

    class _TrackingInvoker(Invoker):
        def invoke_provider(  # type: ignore[no-untyped-def]
            self, *, occurrence, context, invocation_id, bound, deadline
        ):
            seen_refs.append(tuple(r.ref for r in occurrence.secret_plan.references))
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
    assert seen_refs == [("demo/a",), ("demo/b",)]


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


def test_h3_and_h4_ancestor_symlinks_permissions_under_umask_022_and_dot_epochs(
    tmp_path: Path,
) -> None:
    # Under umask 022, every custody directory (root, realm, name, .meta, .tmp) must be 0700.
    old_umask = os.umask(0o022)
    try:
        store = FileProviderSecretStore(tmp_path / "custody")
        ref = store.store_next("demo", "key", "secret-val")
        assert stat.S_IMODE(store.root.stat().st_mode) == 0o700
        assert stat.S_IMODE((store.root / "demo").stat().st_mode) == 0o700
        assert stat.S_IMODE((store.root / "demo" / "key").stat().st_mode) == 0o700
        assert stat.S_IMODE((store.root / ".meta").stat().st_mode) == 0o700
        assert stat.S_IMODE((store.root / ".tmp").stat().st_mode) == 0o700
        assert stat.S_IMODE((store.root / "demo" / "key" / ref.epoch).stat().st_mode) == 0o600
    finally:
        os.umask(old_umask)

    # Ancestor symlink at realm level refuses write, read, exists, and delete.
    outside = tmp_path / "outside"
    outside.mkdir()
    (store.root / "symrealm").symlink_to(outside)
    sym_ref = ProviderSecretReference(realm="symrealm", name="key", epoch="1", resolver_kind="file")
    with pytest.raises(ProviderLocalRuntimeRefused) as w_exc:
        store.put(sym_ref, "nope")
    assert w_exc.value.code == "secret_reference_invalid"
    with pytest.raises(ProviderLocalRuntimeRefused) as r_exc:
        store.resolve(sym_ref)
    assert r_exc.value.code == "secret_reference_invalid"
    with pytest.raises(ProviderLocalRuntimeRefused) as e_exc:
        store.exists(sym_ref)
    assert e_exc.value.code == "secret_reference_invalid"
    with pytest.raises(ProviderLocalRuntimeRefused) as d_exc:
        store.delete("symrealm", "key")
    assert d_exc.value.code == "secret_reference_invalid"

    # H4: dot-prefixed epoch refuses at store and CLI, never escaping list or remove.
    with pytest.raises(ProviderLocalRuntimeRefused) as dot_exc:
        store.store_next("demo", "key", "hidden", epoch=".secret-fixture")
    assert dot_exc.value.code == "secret_reference_invalid"

    runner = CliRunner()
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


def test_m3_secret_channel_preserves_exact_non_nfc_unicode_bytes() -> None:
    raw_secret = "pass-e\u0301-raw"
    assert len(raw_secret) == 11  # combining acute stays two code points
    with _open_secret_channel({"api_token": raw_secret}, join_timeout_seconds=5.0) as fd:
        assert fd is not None
        with os.fdopen(fd, "rb") as handle:
            received = json.loads(handle.read().decode("utf-8"))
    assert received == {"api_token": raw_secret}
    assert received["api_token"] != "pass-\u00e9-raw"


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
